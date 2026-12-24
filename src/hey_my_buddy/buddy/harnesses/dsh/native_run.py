"""One native DSH ACP run over the user's configuration.

The selected CLI loads its own ACP profile, settings, credentials, home/profile
patches, skills and MCP. HOME and DSH_HOME are inherited unchanged. The private
launch patch pins session storage, expresses the existing tool scope, and
leaves title generation and telemetry to the user's native configuration.
The owned connection supplies native configuration readback, tool/update facts,
signed turn receipts and conservative stop evidence. Discovery creates a bare
session without sending a prompt. Worker native resume continues the exact
bound task/session/cwd/buddy with fresh per-attempt mounts; a refusal
fails the turn without a new-session fallback. Worker records and bindings stay
in the task's shared native root; launch controls stay private
to the invocation. Fast and discovery records retain their attempt-private
session path. Optional session records supply observed model and usage facts;
resumed usage counts only an extension of a reliable frozen record boundary.
"""
from __future__ import annotations

from contextlib import nullcontext

import dataclasses
import hashlib
import json
import os
import queue
import secrets
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping

from ....errors import BoardError
from ....json_codec import decode_strict_json
from ....protocol.reasons import reason as make_reason
from ....protocol.owned_process import WindowsCommandLineTooLong, WorkingDirectoryRejected
from ....private_dirs import ensure_private_dir
from ....paths import native_path
from ....private_files import read_bytes, open_read
from ....protocol.internal_models import OptionalFrozenJsonAt
from ...roles.turn_io import private_json
from ...roles.attention import AttentionRecorder
from ..base import BoundSessionServices
from ..version import version_text
from ..native_support import (
    CancelFlag,
    ObserverInterrupt,
    execution_deadline,
    identity_or_none,
    shape_guard,
    utc_now,
)
from ..inquiry_bridge import InquiryBridge
from ..input_admission import admission_error
from ....protocol.input_failure import is_input_too_large
from ....protocol.session_reader import PRIOR_SESSION_TOOL_NAMES
from ..session_receipts import ReceiptError
from ..snapshot_mount import snapshot_coverage_refs, stdio_mcp_entry, stdio_tool_names, verify_mounted_calls
from ..c_two_live import CTwoLiveEndpoint
from ....protocol.activity import ActivityPublisher, MAX_SESSION_ID
from ..run_contract import (
    ActivityPackage,
    MAX_SCHEMA_BYTES,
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
    ProviderRejectionPackage,
    PolicyFact,
    ResultBuddy,
    RunBuddy,
    RunEnd,
    WorkingDirectoryRejection,
    RunFeedback,
    RunRequest,
    RunResult,
    SessionRecordFailure,
    SessionService,
    RunValue,
    StopEvidence,
    StopLayer,
    ToolEvidencePackage,
    UnknownEvents,
    UsagePackage,
    fold_unknown_events,
    unknown_event_name,
)
from ....harness_selection import environment_for, selected
from ..runtime_selection import launch_for
from ..session_record import SessionRecord
from .session_content import DshSessionProjector
from .tool_inventory import read_tool_rows, UNREADABLE, UNRECOGNIZED
from ..acp import AcpClient
from ..acp.client import PermissionPolicy
from ..acp.connection import (
    AcpConnectionClosed, AcpRequestError, AcpTimeout, content_meta, stop_evidence,
)
from ..acp.launch import LaunchOwnershipError
from .protocol import (
    UPDATE_KINDS,
    DshActivity,
    DshToolFacts,
    NativeError,
    RootTurnEvidence,
    text_blocks,
)
from .session_records import (
    RecordBaseline,
    freeze_session_records,
    resumed_session_record_facts,
    session_record_facts,
)

#: Shared permission levels select DSH's native preset on every process launch.
PERMISSION_MODE_ENV = "DSH_PERMISSION_MODE"
READ_ONLY_MODE = "read-only"
PERMISSION_MODES = {"read": READ_ONLY_MODE, "write": "workspace-write",
                    "full": "danger-full-access"}
#: The mode-control tool row the none-scope probe disables together with the
#: tool rows, so no plan-mode tool survives either.
PLAN_MODE_ROW = "plan-mode"
#: The MCP resource row the none scope must also disable: its id is not a
#: ``tool-*`` row, and DSH CLI 0.2.2-rc.1 otherwise keeps exposing
#: ``list_mcp_resources``, ``list_mcp_resource_templates`` and
#: ``read_mcp_resource`` from the built-in ``@deepseek-ai/dsh-mcp-resources``
#: (verified with ``--dump-config``, probes note 2026-11-19).
MCP_RESOURCES_ROW = "mcp-resources"
#: The internal tool-runtime row every no-preset scope keeps: DSH CLI 0.2.2-rc.1
#: names it ``tool-executor-native`` and refuses a turn before model activity
#: when it is disabled ("The selected tool executor is unavailable. Load an
#: executor in this composition before running the agent."; isolated
#: reproduction 2026-11-09); DSH CLI 0.3.0-rc.2 replaces it with
#: ``tool-registry-native`` and refuses with "The selected tool registry is
#: unavailable. Load a native or PTC tool registry in this composition before
#: running the agent." (isolated reproduction 2026-12-15). Neither row is a
#: model-facing tool, and the launch patch only disables rows present in the
#: installed profile's inventory, so keeping both leaves every model-facing tool
#: row disabled on both generations.
TOOL_RUNTIME_ROWS = frozenset({"tool-executor-native", "tool-registry-native"})
#: The web scope keeps the web tools and the native runtime row; DSH CLI
#: 0.2.2-rc.1's working_directory also changes the session's working directory,
#: which this plane never needs. This combination passed the native web probe,
#: the board's judgment included, on DSH CLI 0.2.2-rc.1 (2026-11-07), and
#: loopback request inspection on DSH CLI 0.3.0-rc.2 (2026-12-15) confirmed only
#: ``web_fetch`` and ``web_search`` are exposed. Newly discovered rows are
#: disabled, including disabled defaults.
WEB_SCOPE_RETAINED_ROWS = frozenset({"tool-web"}) | TOOL_RUNTIME_ROWS
NONE_SCOPE_RETAINED_ROWS: frozenset[str] = TOOL_RUNTIME_ROWS
_INVENTORY_REASONS = {UNREADABLE: "dsh-tool-inventory-unreadable",
                      UNRECOGNIZED: "dsh-tool-inventory-format-unrecognized"}
# -- the private session record's launch constants ------------------------------------

#: DSH writes its session rollout under the sessions root this run's launch
#: patch pins. A Worker run pins the task's shared native-root sessions
#: directory — the directory a later attempt of the same micro-task resumes —
#: while the fast and discovery carriers keep the rollout inside their own
#: attempt-private sessions directory.
_SESSIONS_DIRNAME = "sessions"
#: The public row id whose config root is re-pinned to the sessions dir.
_SESSION_ROOT_ROW = "session-persistence-jsonl"

_CLOSE_TIMEOUT = 30.0
_SETTLE_SECONDS = 5.0
_DRAIN_SECONDS = 10.0
_MAX_ANSWER_BYTES = 65536
#: How long an interrupted prompt may keep the loop waiting before the run
#: abandons it and lets the owned group stop end the agent.
_ABANDON_SECONDS = 5.0

_END_REASONS = {"end_turn": None, "max_tokens": "native-max-tokens",
                "max_turn_requests": "native-max-turn-requests", "refusal": "native-refusal"}

#: The end reason of a prompt that returned without any readable stop reason:
#: the native turn's end is a real unknown, never a completed turn and never a
#: refusal of the request.
UNREAD_STOP_REASON = "native-stop-reason-unread"
#: The fixed stage labels whose unrecognized native shapes this run reports as
#: the closed unconfirmed-fact names; the labels are the bounded kind names,
#: never a native payload, path or credential. The shared unknown-event counts
#: carry only the genuinely unknown notification kinds the update pump counted.
UNREAD_SHAPE_KINDS = {"initialize": "initialize-readback", "agentInfo": "agent-info-readback",
                      "configOptions": "config-options-readback", "modelReadback": "model-readback",
                      "effortReadback": "effort-readback"}
#: The one shared unconfirmed name this run can produce: the tool rows the
#: scope declares but the launch patch cannot confirm. Whether the model and
#: effort readback confirmed the selection is read from the result's own
#: checked buddy, never from a second unconfirmed name.
#: The discovery read that could not recognize the session's configuration
#: options: the catalog stays unknown with this reason instead of a complete
#: empty reading.


def _launch_policy(request: RunRequest, state: _RunState, deadline: float) -> tuple[list[dict], dict[str, str]]:
    """Express the scope against every tool row in the current ACP profile."""
    if request.permission in ("none", "web"):
        environment = dict(environment_for())
        record = selected("dsh", environment)
        version = version_text(record.get("version")) if record is not None else None
        state.harness_version = version
        command, launch_environment = launch_for("dsh", environment)
        inventory, problem = read_tool_rows(
            command, environment=environment, launch_environment=launch_environment,
            cwd=request.cwd, private_root=Path(request.private_state.invocation_root), deadline=deadline)
        if problem is not None:
            state.native_facts["toolInventory"] = make_reason(_INVENTORY_REASONS[problem], version=version or "unknown")
            if request.permission == "web" or request.snapshot_query is not None:
                detail = ("could not be read" if problem == UNREADABLE else "has an unrecognized YAML entry format")
                raise NativeError(problem, f"DSH CLI {version or 'unknown'}: tool inventory {detail}; {request.permission} scope unavailable")
        retained = (NONE_SCOPE_RETAINED_ROWS if request.permission == "none" else WEB_SCOPE_RETAINED_ROWS)
        rows = [{"id": name, "disabled": True} for name in (inventory or ()) if name not in retained]
        # The built-in MCP resource row is outside the tool-* inventory.
        rows.append({"id": MCP_RESOURCES_ROW, "disabled": True})
        return [*rows, {"id": PLAN_MODE_ROW, "disabled": True}], {}
    rows = []
    if request.permission == "read" and request.snapshot_query is not None:
        rows = [{"id": MCP_RESOURCES_ROW, "disabled": True}, {"id": PLAN_MODE_ROW, "disabled": True}]
    return rows, {PERMISSION_MODE_ENV: PERMISSION_MODES[request.permission]}


# -- the role-facing service binding ---------------------------------------------


@dataclasses.dataclass(frozen=True)
class SessionServiceMount:
    """The mechanical, process-free binding of one run's session service.

    Everything here is derived without starting anything: the private MCP server
    name and the fully qualified session tool names, the signing bridge the
    session tools read, and the ``session/new`` mount description. The role
    keeps its task prompt text against these exact names and puts the assembled
    input into ``RunRequest.input_text``; the driver mounts this same service
    and verifies the call evidence against it.
    """

    server_name: str
    finish_tool: str
    checkpoint_tool: str | None
    answer_tool: str | None
    bare_tools: tuple[str, ...]
    bridge: dict
    mcp_servers: tuple[dict, ...]
    bridge_config_path: str
    #: The mounted tools' own contracts (``{"name": ..., "inputSchema": ...}``),
    #: exactly the tools the session MCP carrier publishes for this run.
    tool_contracts: tuple[dict, ...] = ()
    prior_session_tools: tuple[str, ...] = ()


@dataclasses.dataclass(frozen=True)
class SessionServices:
    """The role-held service instance of one micro task run (the seam's ``services``).

    The driver sees only this narrow binding: the mechanical mount, the role's
    outcome validator for finish-receipt verification, the optional inquiry
    channel credentials and the controller-owned live endpoint. No board client,
    database handle, execution context or credential file travels in it.
    ``native_stderr`` is the role's own path for the child's captured stderr
    tail; the ACP wrapper owns the capture, and the driver writes it there.
    """

    mount: SessionServiceMount
    validate_outcome: Callable[[object], str | None]
    inquiry: dict | None = None
    live: CTwoLiveEndpoint | None = None
    native_stderr: str | None = None


def prepare_session_service(*, invocation_root: Path, identity: dict, input_sha256: str,
                            attention_path: Path, session_tools: list[dict] | tuple[dict, ...],
                            completion_tool: str,
                            inquiry: dict | None = None,
                            inquiry_tools: tuple[str, ...] = (),
                            delegation_authority: bool = False,
                            prior_sessions: list[dict] | None = None) -> SessionServiceMount:
    """Prepare one run's session-service mount; no process is started.

    The naming is the mechanical rule the native driver and the role share: one
    private MCP server per attempt whose tools DSH presents as
    ``mcp__<server>__<tool>``. The bridge configuration (attempt identity,
    turn-input hash, signing key, attention and optional journal paths) is
    published once here; the session tools and the driver's receipt verification
    read the same values. Nothing here knows the Worker contract or any role's
    business rules: the stdio carrier is the shared
    :mod:`hey_my_buddy.buddy.roles.session_mcp` module the Host consolidated,
    and this mount only names it in the child command.
    """
    root = ensure_private_dir(Path(invocation_root))
    server_name = "hey_my_buddy_" + hashlib.sha256(identity["attemptId"].encode()).hexdigest()[:16]
    qualified = {tool["name"]: f"mcp__{server_name}__{tool['name']}" for tool in session_tools}
    finish_tool = qualified[completion_tool]
    # The checkpoint/answer tools are mounted whenever the session tools carry
    # them, inquiry channel or not: their verified receipts and refusal
    # envelopes are the session-tool seam's own delivery evidence either way.
    # The inquiry channel only decides whether the bridge carries the journal
    # the tools read and which names the role's prompt cites.
    checkpoint_tool = qualified.get("hey_my_buddy_checkpoint")
    answer_tool = qualified.get("hey_my_buddy_answer_inquiry")
    bridge = {"identity": dict(identity), "inputSha256": input_sha256, "key": secrets.token_hex(32),
              "attentionPath": str(attention_path), "delegationAuthority": delegation_authority,
              "toolNames": [tool["name"] for tool in session_tools],
              "finishAcceptedPath": str(root / "finish-accepted.json")}
    if inquiry is not None:
        bridge["inquiryJournalPath"] = inquiry["resultsPath"]
    if prior_sessions:
        bridge["priorSessions"] = prior_sessions
    bridge_path = root / "finish-bridge.json"
    private_json(bridge_path, bridge, exclusive=True)
    mcp = [{"name": server_name, "command": sys.executable,
            "args": ["-m", "hey_my_buddy.buddy.roles.session_mcp", "--config", str(bridge_path)],
            "env": [{"name": "PYTHONPATH", "value": os.environ["PYTHONPATH"]}] if os.environ.get("PYTHONPATH") else []}]
    return SessionServiceMount(
        server_name=server_name, finish_tool=finish_tool,
        checkpoint_tool=checkpoint_tool,
        answer_tool=answer_tool,
        bare_tools=tuple(tool["name"] for tool in session_tools),
        bridge=bridge, mcp_servers=tuple(mcp), bridge_config_path=str(bridge_path),
        tool_contracts=tuple({"name": tool["name"], "inputSchema": tool["inputSchema"]}
                             for tool in session_tools),
        prior_session_tools=tuple(qualified[name] for name in PRIOR_SESSION_TOOL_NAMES) if prior_sessions else ())


def prepare_services(*, invocation_root: Path, identity: dict, input_sha256: str,
                     attention_path: Path, session_tools, completion_tool: str,
                     validate_outcome,
                     inquiry: dict | None, inquiry_tools: tuple[str, ...],
                     native_stderr: str, delegation_authority: bool = False,
                     prior_sessions: list[dict] | None = None) -> BoundSessionServices:
    """Expose only the binding the role actually consumes, without a process.

    The role supplies the mechanical mount and outcome validator.
    ``native_stderr`` is consumed as the micro task stderr-tail mirror; the
    controller injects its optional live endpoint after preparation.
    """
    mount = prepare_session_service(
        invocation_root=invocation_root, identity=identity, input_sha256=input_sha256,
        attention_path=attention_path, session_tools=session_tools,
        completion_tool=completion_tool,
        inquiry=inquiry, inquiry_tools=inquiry_tools,
        delegation_authority=delegation_authority, prior_sessions=prior_sessions)
    return BoundSessionServices(
        description=SessionService(
            tool_names=tuple(f"mcp__{mount.server_name}__{name}" for name in mount.bare_tools)),
        completion_tool=mount.finish_tool, checkpoint_tool=mount.checkpoint_tool,
        answer_tool=mount.answer_tool,
        prior_session_tools=mount.prior_session_tools,
        services=SessionServices(mount=mount, validate_outcome=validate_outcome,
                                 inquiry=inquiry,
                                 native_stderr=native_stderr))


def _inquiry_event_metadata(message: dict) -> dict:
    """The two native metadata items the bridge's live view keeps: kind and tool name.

    Only the ACP update kind and, for tool frames, the tool title are read —
    never reasoning, tool arguments, output or any message body.
    """
    params = message.get("params") if isinstance(message, dict) else None
    kind = tool_name = None
    if isinstance(params, dict):
        update = params.get("update")
        if isinstance(update, dict):
            kind = update.get("sessionUpdate")
            title = update.get("title")
            if kind in ("tool_call", "tool_call_update") and isinstance(title, str):
                tool_name = title
    return {"kind": kind if isinstance(kind, str) and kind else "event", "toolName": tool_name}


def make_inquiry_bridge(*, identity: dict, journal_path: str,
                        attention_path: str | None = None,
                        live: CTwoLiveEndpoint | None = None, redactor=None) -> InquiryBridge:
    """The shared cooperative bridge over this harness's own native error shape."""
    return InquiryBridge(identity=identity, journal_path=journal_path,
                         attention_path=attention_path, live=live, error_factory=NativeError, redactor=redactor,
                         event_metadata=_inquiry_event_metadata)


def check_preparation(spec: dict, environment: dict) -> None:
    """Confirm the capability: a ready installed dsh command, selected or discoverable.

    A service-selected record is confirmed without spawning. Without one, the
    same bounded discovery that :func:`launch_for` falls back to refreshes the
    selection first — the harness's own version handshake is the only thing it
    launches, never a prompt or a model call. A missing or unhealthy command
    refuses here, before any attempt builds a run.
    """
    from ....harness_selection import selected
    record = selected("dsh", environment)
    if record is None:
        from ..discovery import discover
        record = discover("dsh", state_dir=Path(environment["HMB_STATE_DIR"]), environment=environment)
    if not isinstance(record, dict) or record.get("status") != "ready" or not record.get("command"):
        raise BoardError("HARNESS_UNAVAILABLE",
                         "the dsh run needs a selected, ready installed dsh command; refresh the harness selection",
                         harness="dsh")


# The private micro task-binding file name of one native session: the sha256 of the
# session id, exactly the naming the ZCode micro task binding established, filed
# directly under the task's native root.
def _binding_path(native_root: Path, session_id: str) -> Path:
    return Path(native_root) / (hashlib.sha256(session_id.encode()).hexdigest() + ".json")


def _micro_task_binding(request: RunRequest, session_id: str) -> dict:
    """The resumable micro task binding of one session: task, session, cwd, buddy.

    The buddy is the frozen requested selection — the same values the
    native readback confirmed for the turn that wrote the binding.
    """
    return {"taskId": request.identity.task_id, "sessionId": session_id,
            "cwd": request.cwd,
            "buddy": {"provider": request.buddy.provider,
                              "model": request.buddy.model,
                              "effort": request.buddy.effort}}


def _valid_micro_task_binding(request: RunRequest, session_id: str, binding: object) -> bool:
    return binding == _micro_task_binding(request, session_id)


def _continuation_of(request: RunRequest) -> tuple[str, str | None]:
    """The request's continuation mode and the previous session it names.

    The request boundary already refuses a blank previous session identity for
    both modes; this projection only reads the validated value.
    """
    continuation = request.continuation
    if continuation is None:
        return "initial", None
    previous = continuation.previous_session_id
    if continuation.mode == "native-session":
        return "native-session", previous
    return "reconstructed-new-session", previous


def session_facts(native_root: Path, session_id: str | None) -> dict:
    """Storage and visibility facts only; the role decides any reuse.

    A Worker run pins the rollout into the task's shared native-root
    ``sessions`` directory. The native settings and credentials stay in the
    user's DSH home; the session root remains
    separate from the native app's session store. The binding fact is the private
    micro task binding's real presence on disk: it is written only after a
    complete, verified, confirmed-stopped native turn, and its absence is
    the honest fact — presence alone never proves the session resumable;
    the run's continuation facts carry that verdict.
    """
    binding = _binding_path(Path(native_root), session_id) if session_id else None
    note = (
        "a Worker run's session rollout lives under the task's shared native-root sessions "
        "directory, pinned there by this run's private launch patch, while the launch "
        "patch stays in this invocation's private root; the DSH "
        "home, settings and credentials store are loaded by the owning harness; the "
        "session root is separate from the native app store. A resumable micro task binding (task, session, cwd, "
        "buddy) is saved under the native root only after a complete native turn with "
        "verified provenance and a confirmed group stop"
    )
    return {
        "harness": "dsh", "sessionId": session_id, "captured": session_id is not None,
        "storageScope": "task-shared-sessions", "storageOwner": "hey-my-buddy-micro-task",
        "nativeAppVisibility": "not-listed-in-native-app",
        "credentialsStore": "harness-user-store",
        "bindingPresent": binding is not None and native_path(binding).is_file(),
        "note": note,
    }


def validate_turn_provenance(record: dict) -> str | None:
    """The micro task turn needs the ordered finish, settlement and close evidence.

    The expected provenance is exactly what :meth:`RootTurnEvidence.provenance`
    retains, so a real verified receipt is the only shape that passes; a forged,
    foreign-session or reordered record fails here before the turn is imported.
    """
    p = record.get("provenance")
    expected = {"version": 1, "harness": "dsh", "tool": "hey_my_buddy_finish_turn", "turnEnd": "completed",
                "stopReason": "end_turn", "rootSessionMatched": True, "receiptVerified": True,
                "sessionClose": "acknowledged"}
    if not isinstance(p, dict) or any(type(p.get(k)) is not type(v) or p.get(k) != v for k, v in expected.items()):
        return "the dsh turn lacks its completed finish-tool evidence"
    if p.get("nativeSessionId") != record.get("sessionId"):
        return "the dsh native root session does not match the turn record"
    if not isinstance(p.get("toolCallId"), str) or not p["toolCallId"]:
        return "the dsh turn carries no finish tool call identity"
    if not isinstance(p.get("receiptId"), str) or len(p["receiptId"]) != 32:
        return "the dsh turn carries no verified finish receipt identity"
    ordinals = [p.get(k) for k in ("callOrdinal", "resultOrdinal", "settledOrdinal", "sessionCloseOrdinal")]
    if (any(type(value) is not int or value < 0 for value in ordinals)
            or not ordinals[0] < ordinals[1] <= ordinals[2] <= ordinals[3]):
        return "the dsh native evidence is out of order"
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
    return "the dsh turn resume identity is invalid"


def native_evidence(result: RunResult) -> dict:
    """The launch configuration and stream end, without any policy guess."""
    policy = result.effective_policy.tools
    requested = policy.requested.value if policy is not None and policy.requested is not None else None
    settings = requested if isinstance(requested, dict) else {}
    completion = result.completion_evidence
    facts = {"eventCount": result.native_event_count,
             "disabledRows": settings.get("disabledRows"),
             "streamEof": completion.stream_end if completion is not None else None}
    if "permissionMode" in settings:
        facts["nativePolicy"] = settings
    return facts


# -- the run state and the spawn stage --------------------------------------------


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
    scope_rows: list | None = None
    permission_mode: str | None = None
    interrupt_requested: bool = False
    interrupt_basis: str | None = None
    deadline_hit: bool = False
    observer_stopped: bool = False
    prompt_stop_reason: str | None = None
    interrupted_turn_closed: bool = False
    event_count: int = 0
    #: The update pump's cumulative unknown-notification counts. The run's
    #: result projection reads this same mapping; an empty one carries no
    #: stream unknown fact.
    unknown_counts: dict[str, int] = dataclasses.field(default_factory=dict)
    #: The cooperative bridge's own reports, set at settlement; a run without an
    #: inquiry channel reports neither.
    inquiry: dict | None = None
    attention: dict | None = None
    #: The accepted finish's ordered native evidence, retained for the role's
    #: turn record; any earlier failure leaves it unset.
    provenance: dict | None = None
    round_evidence: RootTurnEvidence | None = None
    #: The resumed turn's pre-prompt record freeze, taken after the native
    #: resume answer; ``None`` on every fresh root session.
    record_baseline: RecordBaseline | None = None
    #: How many history notifications the resume replayed were drained as
    #: bootstrap before this turn's prompt; ``None`` when nothing was resumed.
    bootstrap_updates: int | None = None
    #: Actual stop evidence when launch failed after the child was created.
    spawn_failure: dict | None = None
    stop: dict = dataclasses.field(default_factory=dict)


def _remaining(deadline: float) -> float:
    return deadline - time.monotonic()


def _launch_agent(*, cwd: str, invocation_root: Path,
                  sessions_root: Path, scope_rows: list[dict], extra_env: dict[str, str],
                  permission_policy) -> AcpClient:
    """Launch ACP with the user's configuration and a private session root.

    The public patch pins session records and their JSON projection storage
    and expresses the existing tool scope. HOME and DSH_HOME are inherited;
    title generation and telemetry follow the user's native configuration.
    """
    incoming = dict(environment_for())
    command, launch_environment = launch_for("dsh", incoming)
    argv = [*command, "--profile", "acp"]
    rows = [{"id": _SESSION_ROOT_ROW, "config": {"root": str(sessions_root)}},
            {"id": "storage-json", "config": {"root": str(sessions_root.parent / "storages")}},
            *scope_rows]
    patch_path = invocation_root / "dsh-launch-patch.json"
    private_json(patch_path, rows, exclusive=True)
    argv += ["--patch", str(patch_path)]
    try:
        return AcpClient.start(argv, private_root=invocation_root,
                               extra_env=extra_env or None, source_environment=incoming,
                               launch_environment=launch_environment, cwd=Path(cwd),
                               permission_policy=permission_policy)
    except LaunchOwnershipError as error:
        # The child existed; preserve its observed stop facts.
        failure = NativeError("harness-unavailable",
                              "the ACP agent failed after launch")
        failure.spawn_evidence = error.evidence
        raise failure from None
    except WindowsCommandLineTooLong as error:
        failure = NativeError(error.code, str(error))
        failure.spawn_evidence = {"phase": "pre-spawn-validation", "created": False,
                                  "groupObserved": "gone", "shutdownConfirmed": True}
        raise failure from None
    except OSError:
        raise NativeError("harness-unavailable", "The selected DSH executable could not start") from None


def _native_call(call, *, code: str, message: str):
    """One native request: refusals stay stage-specific, expiry is the run deadline."""
    try:
        return call()
    except AcpRequestError as error:
        failure = NativeError(code, f"{message}: the native agent refused {error.method}")
        failure.native_error = admission_error(error.method, error.error)
        raise failure from None
    except AcpTimeout:
        raise NativeError("deadline", f"{message}: the run's overall deadline expired") from None
    except AcpConnectionClosed:
        raise NativeError("transport-error",
                          f"{message}: the native agent connection ended before the answer") from None


def _note_native_shape(facts: dict, label: str, value: object) -> None:
    """Fixed stage labels and redacted metadata over the bounded ACP response."""
    prior = facts.get(label)
    facts[label] = {"status": "unknown", "count": (prior["count"] if prior else 0) + 1,
                    "shape": type(value).__name__, "contentMeta": content_meta(value)}


def _initialize(client: AcpClient, facts: dict, deadline: float) -> str | None:
    """The protocol handshake; the version text is optional metadata."""
    result = _native_call(lambda: client.initialize(timeout=_remaining(deadline)),
                          code="harness-unavailable", message="the ACP initialize failed")
    if not isinstance(result, dict):
        _note_native_shape(facts, "initialize", result)
        return None
    info = result.get("agentInfo")
    if info is not None and not isinstance(info, dict):
        _note_native_shape(facts, "agentInfo", info)
    version = info.get("version") if isinstance(info, dict) else None
    return version_text(version)


# -- the configuration stage -------------------------------------------------------


def _declared_model_value(options: list, buddy: RunBuddy) -> str:
    """The declared model option value string for this run's provider and model."""
    for option in options or []:
        if not isinstance(option, dict) or option.get("id") != "model":
            continue
        for group in option.get("options") or []:
            if not isinstance(group, dict):
                continue
            for entry in group.get("options") or []:
                if not isinstance(entry, dict) or not isinstance(entry.get("value"), str):
                    continue
                try:
                    parsed = json.loads(entry["value"])
                except ValueError:
                    continue
                if (isinstance(parsed, list) and len(parsed) == 2
                        and parsed[0] == buddy.provider and parsed[1] == buddy.model):
                    return entry["value"]
    raise NativeError("buddy-unavailable",
                      "the requested DSH provider/model is not in the native declared options")


def _declared_effort_value(options: list, buddy: RunBuddy) -> str:
    """The declared reasoning-effort value for this run's effort."""
    for option in options or []:
        if not isinstance(option, dict) or option.get("id") != "reasoning_effort":
            continue
        declared = [entry.get("value") for entry in (option.get("options") or [])
                    if isinstance(entry, dict) and isinstance(entry.get("value"), str)]
        if buddy.effort in declared:
            return buddy.effort
        break
    raise NativeError("invalid-buddy",
                      "the requested reasoning effort is not a declared native option")


def _readback(options: object, option_id: str) -> str | None:
    if not isinstance(options, list):
        return None
    for option in options or []:
        if isinstance(option, dict) and option.get("id") == option_id:
            value = option.get("currentValue")
            return value if isinstance(value, str) else None
    return None


def _configure(client: AcpClient, session_id: str, snapshot: dict,
               buddy: RunBuddy, facts: dict, deadline: float) -> dict:
    """The one model/effort selection site: declared values in, readback out.

    Recognized selectors are set through ``session/set_config_option`` and
    confirmed only from the response's own option group. A session whose
    configuration options were not read at all is a run that cannot hand its
    requested selection to the native side: the shape fact is recorded and the
    run refuses before any prompt, instead of letting the session's own
    configuration answer for a buddy this run never selected. A readback that
    is merely unreadable stays a fact: the call was made, so the turn
    continues, checked values stay unset and requested values never stand in
    for checked ones. DSH emits no configuration notifications to wait for.
    """
    options = snapshot.get("configOptions") if isinstance(snapshot, dict) else None
    if not isinstance(options, list):
        _note_native_shape(facts, "configOptions", options)
        raise NativeError("buddy-unavailable",
                          "the native session configuration options had an unrecognized shape")
    model_value = _declared_model_value(options, buddy)
    effort_value = _declared_effort_value(options, buddy)
    echoed = _native_call(lambda: client.set_config_option(session_id, "model", model_value,
                                                           timeout=_remaining(deadline)),
                          code="buddy-unavailable", message="the native model selection failed")
    model_options = echoed.get("configOptions") if isinstance(echoed, dict) else None
    model_readback = _readback(model_options, "model")
    if model_readback is None:
        _note_native_shape(facts, "modelReadback", model_options)
    elif model_readback != model_value:
        raise NativeError("buddy-mismatch", "the native session did not retain the requested model")
    echoed = _native_call(lambda: client.set_config_option(session_id, "reasoning_effort", effort_value,
                                                           timeout=_remaining(deadline)),
                          code="invalid-buddy", message="the native effort selection failed")
    effort_options = echoed.get("configOptions") if isinstance(echoed, dict) else None
    effort_readback = _readback(effort_options, "reasoning_effort")
    if effort_readback is None:
        _note_native_shape(facts, "effortReadback", effort_options)
    elif effort_readback != effort_value:
        raise NativeError("buddy-mismatch", "the native session did not retain the requested reasoning effort")
    return {"provider": buddy.provider if model_readback is not None else None,
            "model": buddy.model if model_readback is not None else None,
            "effort": buddy.effort if effort_readback is not None else None}


# -- the update pump and the observer seam ------------------------------------------


class _RunFacts:
    """The cumulative, normalized facts of one run, as the observer sees them.

    The unknown-kind counts accumulate in the run state's own mapping, so the
    live observer statistics and the result's native-evidence projection read
    one object rather than two copies.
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
            # DSH has no separate marker-frame family: every tool frame is
            # already a projected fact counted in toolCalls.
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
    """The reject-only permission policy plus the attention fact it produces.

    The answers come from the shared :class:`PermissionPolicy` — this policy
    never allows an escalation — and every refusal is recorded where the role
    reads attention facts, so the role's own completion rule can refuse a
    ``completed`` outcome. The shared recorder writes the identity-bound
    attention file and shares its request list with an inquiry bridge when
    present. A write failure fails the connection and therefore the run.
    """

    def __init__(self, recorder: AttentionRecorder):
        self._policy = PermissionPolicy()
        self._recorder = recorder

    def decide(self, params, *, operation: str):
        outcome, basis = self._policy.decide(params, operation=operation)
        record = {"ts": utc_now(), "outcome": outcome.get("outcome"), "basis": basis[:400],
                  "operation": operation}
        self._recorder.record(record)
        return outcome, basis


# -- the one run -------------------------------------------------------------------


def _root_model_activity(update: dict) -> bool:
    """Native ACP evidence of assistant content, reasoning, a tool call or output."""
    kind = update.get("sessionUpdate")
    if kind in ("tool_call", "tool_call_update"):
        return isinstance(update.get("toolCallId"), str) and bool(update["toolCallId"])
    if kind in ("agent_message_chunk", "agent_thought_chunk"):
        content = update.get("content")
        return isinstance(content, dict) and any(
            isinstance(content.get(key), str) and bool(content[key])
            for key in ("text", "content"))
    if kind == "usage_update":
        return any(type(update.get(key)) is int and update[key] > 0
                   for key in ("outputTokens", "reasoningTokens"))
    return False


def _fold_update(message: object, state: _RunState, *, facts: _RunFacts, tools: DshToolFacts,
                 activity: DshActivity, evidence: RootTurnEvidence | None,
                 inquiry_bridge: InquiryBridge | None = None) -> bool:
    """Fold one native notification in; return whether a new retained fact appeared.

    Projection precedes every judgment: the tool facts, the unknown-event
    classification and the bridge's bounded live view run before the micro task
    evidence, so a foreign or malformed frame still lands in the retained facts.
    Nothing here fails the run; a verified receipt inside the evidence advances
    the journal through the evidence's own callbacks.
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
        output = _root_model_activity(update)
        state.root_model_activity |= output
        state.model_responded |= output
    activity.note(message, state.event_count)
    if inquiry_bridge is not None:
        inquiry_bridge.note_event(message, activity.phase)
    return True


def run(request: RunRequest, *, observer: Callable[[Mapping[str, Any]], RunFeedback],
        services: Any, cancelled: Callable[[], bool]) -> RunResult:
    """Run one native DSH execution: the single native path of this harness."""
    micro_task = bool(request.session_services)
    # The continuation is the request's own fact: only the micro task Worker
    # carrier resumes a native session; the fast and review carriers rebuild a
    # fresh root session whatever they carry.
    mode, previous = _continuation_of(request)
    deadline = execution_deadline(request.budget.timeout_seconds)
    cancel = CancelFlag(cancelled)
    invocation_root = ensure_private_dir(Path(request.private_state.invocation_root))
    native_root = ensure_private_dir(Path(request.private_state.native_root))
    if micro_task:
        # The Worker run's shared rollout root is the task's native root — the
        # root a later attempt of the same micro-task resumes — while this
        # invocation's own private root holds the launch
        # patch and bridge material. The fast and discovery
        # carriers keep everything inside their own attempt-private native root.
        sessions_root = ensure_private_dir(native_root / _SESSIONS_DIRNAME)
    else:
        sessions_root = ensure_private_dir(native_root / "dsh-home" / _SESSIONS_DIRNAME)
    state = _RunState()
    facts = _RunFacts(state.unknown_counts)
    tools = DshToolFacts({"harness": "dsh", "taskId": request.identity.task_id,
                          "attemptId": request.identity.attempt_id,
                          "generation": request.identity.generation},
                         state_dir=Path(request.private_state.state_dir),
                         session_tools=stdio_tool_names(request.snapshot_query)
                         if request.snapshot_query is not None else ())
    activity = DshActivity()
    session_record = (SessionRecord(request.session_record_path, request.identity.attempt_id,
                                    redactor=request._redactor,
                                    failure=request.session_record_failure.to_payload()
                                    if request.session_record_failure is not None else None)
                      if request.session_record_path is not None else None)
    with (session_record.protect() if session_record is not None else nullcontext()):
        session = (session_record.project(DshSessionProjector, session_record)
                   if session_record is not None else None)
        # The cooperative inquiry bridge lives in this process because only it holds
        # the native connection; it queues questions for the root's own checkpoint
        # tool and journals delivered/answered state after the verified receipt.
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
        client: AcpClient | None = None
        sessions: list[str] = []
        evidence: RootTurnEvidence | None = None
        raw_answer: str | None = None
        drained: bool | None = None
        pump: _Pump | None = None

        def denied_count() -> int:
            if client is None:
                return 0
            connection_facts = client.facts()
            return connection_facts["deniedInteractionCount"] + connection_facts["permissionDecisionCount"]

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

        def fold(message: object) -> bool:
            state.event_count += 1
            if session is not None:
                session.record.project(session.observe_notification, message)
            changed = _fold_update(message, state, facts=facts, tools=tools, activity=activity,
                                   evidence=state.round_evidence, inquiry_bridge=inquiry_bridge)
            return changed

        def send_cancel(session: str | None) -> None:
            if client is None or session is None or state.interrupt_requested:
                return
            state.interrupt_requested = True
            state.interrupt_basis = ("observer-request" if state.observer_stopped
                                     else "deadline-budget" if state.deadline_hit
                                     else "session-cancel-notification")
            try:
                client.cancel(session, timeout=10.0)
            except (AcpTimeout, AcpConnectionClosed, BoardError):
                pass  # the stop collection still owns the group; the cancel is a transport fact

        try:
            if mode == "native-session":
                # Eligibility confirms existence only: the private micro task binding this
                # run itself wrote for that exact session, micro task, checkout and
                # configuration. Nothing vendor-side is statically proven here, and
                # a missing or foreign binding fails the run before any process
                # exists, inside the same honest error result as every other stage.
                try:
                    binding = decode_strict_json(read_bytes(_binding_path(native_root, previous)))
                except (OSError, ValueError):
                    raise NativeError("native-resume-unavailable",
                                      "the previous native session has no private micro task binding") from None
                if not _valid_micro_task_binding(request, previous, binding):
                    raise NativeError("native-resume-unavailable",
                                      "the previous native session does not match this micro task, "
                                      "checkout and buddy")
            scope_rows, extra_env = _launch_policy(request, state, deadline)
            state.scope_rows = scope_rows
            state.permission_mode = extra_env.get(PERMISSION_MODE_ENV)
            policy = (_AttentionPolicy(AttentionRecorder(
                                           Path(services.mount.bridge["attentionPath"]),
                                           identity=services.mount.bridge["identity"],
                                           redactor=request._redactor,
                                           requests=inquiry_bridge.attention if inquiry_bridge is not None else None,
                                           on_record=inquiry_bridge.publish_attention if inquiry_bridge is not None else None))
                      if micro_task else PermissionPolicy())
            client = _launch_agent(cwd=request.cwd,
                                   invocation_root=invocation_root,
                                   sessions_root=sessions_root,
                                   scope_rows=scope_rows, extra_env=extra_env,
                                   permission_policy=policy)
            state.harness_version = _initialize(client, state.native_facts, deadline)
            pump = _Pump(client.connection)
            if micro_task:
                _micro_task_round(client=client, pump=pump, request=request, services=services,
                                deadline=deadline, cancel=cancel, state=state, tools=tools,
                                activity=activity, sessions=sessions,
                                inquiry_bridge=inquiry_bridge, sessions_root=sessions_root,
                                fold=fold, notify=notify, session=session,
                                denied=denied_count, send_cancel=send_cancel)
                if state.status != "unknown":
                    state.status = "ok"
                    notify(settled=True)
            else:
                raw_answer = _final_message_rounds(
                    client=client, pump=pump, request=request, deadline=deadline, cancel=cancel,
                    state=state, facts=facts, tools=tools, activity=activity, sessions=sessions,
                    fold=fold, notify=notify, denied=denied_count, send_cancel=send_cancel, session=session)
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
                # Closing before the process disappears keeps an after-end question
                # honest instead of leaving a dangling observation; the reports are
                # retained as evidence references whatever the run's end was.
                inquiry_bridge.close()
                state.inquiry = inquiry_bridge.report()
                state.attention = inquiry_bridge.attention_report()
        evidence = state.round_evidence
        if session is not None:
            session.record.project(session.close)
        if sessions:
            if state.record_baseline is not None:
                record = resumed_session_record_facts(sessions_root, state.record_baseline)
                record["bootstrapUpdates"] = state.bootstrap_updates
                record["sessionIdentitySource"] = "resume-request"
            else:
                record = session_record_facts(sessions_root, sessions)
        else:
            record = None
        continuation = None
        completed = state.status == "ok" and state.provenance is not None
        interrupted = (state.status == "cancelled" and state.interrupt_requested
                       and state.prompt_stop_reason == "cancelled" and state.interrupted_turn_closed)
        if micro_task and sessions and (completed or interrupted) and state.stop.get("shutdown") is True:
            # The reusable binding needs the complete native turn, its verified
            # provenance or acknowledged cancellation, plus the really-gone group.
            session_id = sessions[-1]
            expected = _micro_task_binding(request, session_id)
            try:
                binding_file = _binding_path(native_root, session_id)
                private_json(binding_file, expected, exclusive=True)
            except (OSError, ValueError, BoardError):
                continuation = ContinuationFacts(resumable=False)
            else:
                continuation = ContinuationFacts(resumable=True)
        return _build_result(request, state=state, tools=tools, activity=activity, client=client,
                             sessions=sessions, evidence=evidence, raw_answer=raw_answer,
                             correction_count=state.correction_count, drained=drained,
                             invocation_root=invocation_root, record=record,
                             stderr_mirror=services.native_stderr if micro_task else None,
                             continuation=continuation).model_copy(
                                 update={"session_record_failure": SessionRecordFailure(**session_record.failure)
                                         if session_record is not None and session_record.failure is not None
                                         else request.session_record_failure})


# -- the session/prompt stages shared by both carriers -------------------------------


def _open_session(*, client: AcpClient, request: RunRequest, servers: list,
                  state: _RunState, tools: DshToolFacts, activity: DshActivity,
                  sessions: list, deadline: float) -> tuple[str, dict]:
    """The one session-open site: a fresh root session with this run's mounts."""
    snapshot = _native_call(lambda: client.new_session(request.cwd, mcp_servers=servers,
                                                       timeout=_remaining(deadline)),
                            code="session-open-failed", message="the native session could not be created")
    session_id = snapshot.get("sessionId") if isinstance(snapshot, dict) else None
    if not isinstance(session_id, str) or not session_id:
        raise NativeError("wrong-native-session", "the native agent did not open a root session")
    _validate_root_session_id(session_id)
    state.session_opened = True
    sessions.append(session_id)
    tools.add_root(session_id)
    activity.session_id = session_id
    return session_id, snapshot


def _resume_session(*, client: AcpClient, request: RunRequest, servers: list,
                    state: _RunState, tools: DshToolFacts, activity: DshActivity,
                    sessions: list, previous: str, deadline: float) -> tuple[str, dict]:
    """The one session-resume site: the exact previous root session, remounted.

    The resume request itself names the session identity — the observed resume
    answer carries no session id, so none is fabricated — and an answer that
    does echo one accepts only the requested identity. The mounts are this
    attempt's own: the completion and inquiry service the prompt verifies
    against is the one this request bound, never the previous attempt's.
    """
    _validate_root_session_id(previous)
    snapshot = _native_call(lambda: client.resume_session(previous, request.cwd,
                                                          mcp_servers=servers,
                                                          timeout=_remaining(deadline)),
                            code="native-resume-failed",
                            message="the native session could not be resumed")
    echoed = snapshot.get("sessionId") if isinstance(snapshot, dict) else None
    if isinstance(echoed, str) and echoed and echoed != previous:
        raise NativeError("wrong-native-session",
                          "the resumed native session identity differs from the requested session")
    state.session_opened = True
    sessions.append(previous)
    tools.add_root(previous)
    activity.session_id = previous
    return previous, snapshot


def _validate_root_session_id(session_id: str) -> None:
    if len(session_id) > MAX_SESSION_ID:
        raise NativeError("invalid-protocol", "the native session identity exceeds the protocol limit")


def _prompt_and_observe(*, client: AcpClient, pump: _Pump, session_id: str, input_text: str,
                        deadline: float, cancel: CancelFlag, state: _RunState,
                        fold, notify, activity: DshActivity, denied: Callable[[], int],
                        send_cancel, session: DshSessionProjector | None) -> dict:
    """The one prompt/observe site: send once, fold updates, honor stop feedback.

    The prompt runs on its own thread because the ACP response only arrives at
    the turn's end; the run loop owns every update, the cancel flag, the overall
    deadline and the role's feedback while it streams.
    """
    if cancel.is_set() or _remaining(deadline) <= 0:
        if _remaining(deadline) <= 0:
            state.deadline_hit = True
        raise NativeError("cancelled" if cancel.is_set() else "deadline",
                          "the owned DSH execution was cancelled" if cancel.is_set()
                          else "the run's overall deadline expired before the prompt")
    if session is not None:
        session.record.project(session.start_prompt, session_id, input_text,
                             f"{session_id}/{time.monotonic_ns()}")
    state.root_model_activity = False
    activity.note_prompt()
    result: dict = {}
    initial = not state.initial_request_attempted
    state.initial_request_attempted = True
    if initial:
        state.native_request_sent = None

    prompt_lock = threading.Lock()
    prompt_aborted = False
    prompt_sent = False

    def on_prompt_sent() -> None:
        nonlocal prompt_sent
        with prompt_lock:
            prompt_sent = True
        if initial:
            state.native_request_sent = True
        else:
            state.correction_count += 1

    def send() -> None:
        nonlocal prompt_aborted
        with prompt_lock:
            if prompt_aborted or cancel.is_set() or _remaining(deadline) <= 0:
                prompt_aborted = True
                if _remaining(deadline) <= 0:
                    state.deadline_hit = True
                if initial:
                    state.native_request_sent = False
                return
        try:
            result["value"] = client.prompt(session_id, input_text, timeout=_remaining(deadline),
                                             on_sent=on_prompt_sent)
        except BaseException as error:  # noqa: BLE001 - the loop maps every failure below
            result["error"] = error

    thread = threading.Thread(target=send, daemon=True, name="dsh-acp-prompt")
    thread.start()
    notify()
    interrupted = False
    interrupted_at: float | None = None
    denied_seen = -1

    while thread.is_alive() or not pump.empty():
        if not interrupted and (cancel.is_set() or _remaining(deadline) <= 0):
            with prompt_lock:
                if _remaining(deadline) <= 0:
                    state.deadline_hit = True
                can_cancel = prompt_sent
                if not can_cancel:
                    prompt_aborted = True
            if can_cancel:
                send_cancel(session_id)
                interrupted, interrupted_at = True, time.monotonic()
        elif interrupted and thread.is_alive() and time.monotonic() - interrupted_at > _ABANDON_SECONDS:
            # The agent never answered the interrupt: abandon the prompt and let
            # the stop collection end the owned group; no result may come of it.
            raise NativeError("cancelled" if cancel.is_set() else "deadline",
                              "the native prompt did not answer after the interrupt")
        try:
            message = pump.get(timeout=0.05)
        except queue.Empty:
            message = None
        if message is not None and fold(message) or denied() != denied_seen:
            denied_seen = denied()
            notify()
    thread.join(timeout=5.0)
    if prompt_aborted and not prompt_sent:
        raise NativeError("cancelled" if cancel.is_set() else "deadline",
                          "the owned DSH execution was cancelled" if cancel.is_set()
                          else "the run's overall deadline expired before the prompt")
    if "error" in result:
        error = result["error"]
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
                raise NativeError("cancelled", "the owned DSH execution was cancelled")
            raise NativeError("invalid-protocol", "the native prompt exceeded its budget without a deadline")
        raise error
    value = result.get("value")
    return value if isinstance(value, dict) else {}


def _settle_stop_reason(state: _RunState, stop_reason: object) -> str | None:
    """Map the native stop reason to the run's end; ``None`` means success.

    A prompt that returns without a readable stop reason is a real unknown end:
    the state keeps that fact, the carrier still closes the session and collects
    its evidence, and no unreadable end ever becomes a completed turn or a
    refusal of the run.
    """
    if not isinstance(stop_reason, str) or not stop_reason:
        state.status = "unknown"
        state.reason = UNREAD_STOP_REASON
        state.error_text = "the native prompt returned no readable stop reason"
        return UNREAD_STOP_REASON
    state.prompt_stop_reason = stop_reason
    if stop_reason == "end_turn":
        return None
    if stop_reason == "cancelled":
        return "native-cancelled"
    return _END_REASONS.get(stop_reason, "native-stop")


def _close_session(client: AcpClient, session_id: str, *, deadline: float) -> None:
    """Await the required close fact under the same execution deadline."""
    _native_call(lambda: client.close_session(session_id, timeout=_remaining(deadline)),
                 code='session-close-unconfirmed', message='the native session close was not acknowledged')


# -- the two carriers ---------------------------------------------------------------


def _final_message_rounds(*, client: AcpClient, pump: _Pump, request: RunRequest,
                          deadline: float, cancel: CancelFlag, state: _RunState,
                          facts: _RunFacts, tools: DshToolFacts, activity: DshActivity,
                          sessions: list, fold, notify, denied, send_cancel,
                          session: DshSessionProjector | None) -> str | None:
    """The final-message carrier: one fresh root session per executed correction.

    The scope only decides the native tool settings; the value carrier follows
    the run's own service binding alone. Each round takes its answer from the
    turn's message chunks and offers the settled fact to the role observer,
    whose correction — how often is the role's rule — opens the next session on
    the same process and the same total deadline.
    """
    input_text = request.input_text
    # The mounted snapshot service rides on the request, never on the Worker
    # completion binding: every scope that reaches this carrier mounts it
    # under the fixed server name (ADR-035 decision 3).
    servers = [stdio_mcp_entry(request.snapshot_query)] if request.snapshot_query is not None else []
    while True:
        session_id, snapshot = _open_session(client=client, request=request, servers=servers,
                                             state=state, tools=tools, activity=activity,
                                             sessions=sessions, deadline=deadline)
        state.configured = True
        state.checked = _configure(client, session_id, snapshot, request.buddy,
                                   state.native_facts, deadline)
        raw_parts: list[str] = []
        raw_bytes = 0

        def chunk_fold(message: object) -> bool:
            nonlocal raw_bytes
            changed = fold(message)
            params = message.get("params") if isinstance(message, dict) else None
            # Only this round's own session/new root contributes the final
            # text: a foreign or earlier round's chunk is isolated as an
            # unknown-origin fact and is never this round's answer.
            if isinstance(params, dict) and params.get("sessionId") != session_id:
                update = params.get("update")
                if isinstance(update, dict) and update.get("sessionUpdate") == "agent_message_chunk":
                    facts.note_unknown("foreign-root-text")
                return changed
            update = params.get("update") if isinstance(params, dict) else None
            if isinstance(update, dict) and update.get("sessionUpdate") in ("tool_call", "tool_call_update"):
                # DSH narrates between tool calls; the structured answer is the
                # final assistant segment after the last tool call of the turn
                # (DSH CLI 0.2.2-rc.1, probes note 2026-11-19), so any earlier
                # narration segment is dropped when a later tool call arrives.
                raw_parts.clear()
                raw_bytes = 0
                return changed
            if isinstance(update, dict) and update.get("sessionUpdate") == "agent_message_chunk":
                for text in text_blocks(update.get("content")):
                    encoded = text.encode()
                    if raw_bytes + len(encoded) > _MAX_ANSWER_BYTES:
                        raise NativeError("answer-too-large", "no bounded native answer")
                    raw_bytes += len(encoded)
                    raw_parts.append(text)
            return changed

        value = _prompt_and_observe(client=client, pump=pump, session_id=session_id,
                                    input_text=input_text, deadline=deadline, cancel=cancel,
                                    state=state, fold=chunk_fold, notify=notify, activity=activity,
                                    denied=denied, send_cancel=send_cancel, session=session)
        failure = _settle_stop_reason(state, value.get("stopReason"))
        if state.status == "unknown":
            # The turn's end could not be read: the session still closes and the
            # stream still drains, but no answer of an unreadable turn is ever
            # published as settled.
            tools.close_root(session_id)
            _close_session(client, session_id, deadline=deadline)
            return None
        if failure is not None:
            raise NativeError(failure, f"the native turn stopped with reason {state.prompt_stop_reason!r}")
        raw = "".join(raw_parts) if raw_parts else None
        tools.close_root(session_id)
        _close_session(client, session_id, deadline=deadline)
        feedback = notify(settled=True, raw=raw)
        if feedback.action == "correct":
            input_text = feedback.input_text
            continue
        return raw


def _micro_task_round(*, client: AcpClient, pump: _Pump, request: RunRequest,
                    services: SessionServices, deadline: float, cancel: CancelFlag,
                    state: _RunState, tools: DshToolFacts, activity: DshActivity,
                    sessions: list,
                    inquiry_bridge: InquiryBridge | None, sessions_root: Path,
                    fold, notify, session: DshSessionProjector | None,
                    denied, send_cancel) -> None:
    """The micro task completion-tool carrier: one root turn, one verified receipt.

    The same session-open, configuration and prompt sites run with the mounted
    session service; the value is the signed receipt's outcome and nothing else.
    A ``native-session`` continuation resumes the exact previous root session
    instead of opening one — the pump's notifications that arrived before the
    resume answer are the replayed history of that session, so they are drained
    as bootstrap before the prompt and never counted as this turn's tool,
    model-start, completion or activity facts, and the pre-prompt record freeze
    bounds the turn's own usage. A failed or refused finish call keeps the turn
    alive for the root's own corrected retry, exactly like the other carrier of
    this seam. The inquiry bridge activates with the root session and closes at
    settlement: an idle or finished agent is never woken for an inquiry.
    """
    mount = services.mount
    mode, previous = _continuation_of(request)
    if mode == "native-session":
        session_id, snapshot = _resume_session(client=client, request=request,
                                               servers=list(mount.mcp_servers), state=state,
                                               tools=tools, activity=activity, sessions=sessions,
                                               previous=previous, deadline=deadline)
        # The ordering boundary of the public protocol: every notification the
        # agent sent before its resume answer is replayed history, already
        # enqueued by the reader thread in order; draining it here keeps the
        # old turns' tool, model, receipt and activity facts out of this turn
        # while retaining their count as the run's own bootstrap fact.
        state.bootstrap_updates = len(pump.drain())
        # Freeze the existing records after the resume answer and before this
        # turn's prompt: whatever the turn appends beyond this boundary is the
        # only usage, assistant text, model identity and turn end this run
        # reports, and nothing is projected by subtracting cumulative counters.
        state.record_baseline = freeze_session_records(sessions_root, session_id)
    else:
        session_id, snapshot = _open_session(client=client, request=request,
                                             servers=list(mount.mcp_servers),
                                             state=state, tools=tools, activity=activity,
                                             sessions=sessions, deadline=deadline)
    def accept_finish_receipt(receipt: dict) -> None:
        # Published the moment the receipt becomes this turn's fixed answer:
        # the session-tools bridge reads this marker to answer a repeated
        # finish call with the truth instead of a second receipt.
        private_json(Path(mount.bridge["finishAcceptedPath"]),
                     {"receiptId": receipt["receiptId"]}, exclusive=True)

    evidence = RootTurnEvidence(
        session_id, mount.finish_tool, mount.bridge,
        checkpoint_name=mount.checkpoint_tool, answer_name=mount.answer_tool,
        on_delivery=(lambda receipt, call_id: inquiry_bridge.deliver_inquiries(receipt, call_id))
        if inquiry_bridge is not None else None,
        on_answer=(lambda receipt, call_id: inquiry_bridge.record_answer(receipt, call_id))
        if inquiry_bridge is not None else None,
        validate_outcome=services.validate_outcome, mounted_tools=mount.bare_tools,
        on_finish_receipt=accept_finish_receipt)
    state.round_evidence = evidence
    if inquiry_bridge is not None:
        inquiry_bridge.activate(session_id)
    state.configured = True
    state.checked = _configure(client, session_id, snapshot, request.buddy,
                               state.native_facts, deadline)
    publisher = ActivityPublisher(services.live.publish_activity if services.live else None)

    def micro_task_fold(message: object) -> bool:
        changed = fold(message)
        if changed:
            publisher.publish(activity.payload())
        return changed

    value = _prompt_and_observe(client=client, pump=pump, session_id=session_id,
                                input_text=request.input_text, deadline=deadline, cancel=cancel,
                                state=state, fold=micro_task_fold, notify=notify, activity=activity,
                                denied=denied, send_cancel=send_cancel, session=session)
    if value.get("stopReason") == "cancelled":
        # A cancelled turn owes no finish receipt; the reason, not a missing
        # tool, is what the turn's end means.
        state.prompt_stop_reason = "cancelled"
        if state.interrupt_requested:
            _close_session(client, session_id, deadline=time.monotonic() + _CLOSE_TIMEOUT)
            state.interrupted_turn_closed = True
        raise NativeError("native-cancelled", "the native root turn stopped cancelled")
    failure = _settle_stop_reason(state, value.get("stopReason"))
    if state.status == "unknown":
        # The end is a real unknown: the session close still completes, but the
        # turn is never settled, so no receipt becomes a turn, no provenance is
        # written and no resumable binding is established.
        _close_session(client, session_id, deadline=deadline)
        return
    if failure is not None:
        raise NativeError(failure, f"the native turn stopped with reason {state.prompt_stop_reason!r}")
    evidence.settle(state.event_count, value.get("stopReason"))
    if inquiry_bridge is not None:
        # Stop accepting questions the instant the root turn settled: an idle
        # or finished agent is never woken for an inquiry.
        inquiry_bridge.close()
    activity.phase = "finishing"
    publisher.publish(activity.payload())
    _close_session(client, session_id, deadline=deadline)
    # The close was acknowledged: the accepted finish's ordered native evidence
    # is complete and is retained for the role's turn record.
    state.provenance = evidence.provenance(close_ordinal=state.event_count,
                                           event_count=state.event_count)


# -- collection, stop facts and the result -------------------------------------------


def _collect(*, client: AcpClient | None, pump: _Pump | None, state: _RunState,
             tools: DshToolFacts, sessions: list, deadline: float, cancel: CancelFlag,
             fold, notify) -> bool | None:
    """Stop the owned group and read every late frame; unknown stays unknown.

    The EOF drain keeps every stopped-stream frame: each late fact reaches the
    role observer, and only the observer's stop — never the driver's scope
    reading — marks the stream incomplete. The owned handle supplies the stop
    sequence; an unconfirmed stop retains the actual group observation.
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
        state.error_text = "the owned DSH execution was cancelled"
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
    return drained_complete


def _drain_late(pump: _Pump | None, state: _RunState, fold, notify) -> bool:
    """Fold every buffered frame after EOF and hand each new fact to the role.

    The role observer still rules on late facts: a fact that reaches it during
    this tail is judged like any other, so a no-tool role can still refuse the
    run — its stop here cancels the run (the native turn already ended) and
    marks the stream incomplete. A fold failure keeps the retained facts but
    leaves the stream unproven; nothing in this tail can drop a fact or the
    whole result.
    """
    if pump is None:
        return False
    complete = True
    role_stopped = False
    for message in pump.drain():
        try:
            changed = fold(message)
        except (NativeError, ReceiptError):
            complete = False
            continue
        except BoardError:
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
_dsh_tool_package = shape_guard(ToolEvidencePackage)
_usage_package = shape_guard(UsagePackage)
_provider_rejection_package = shape_guard(ProviderRejectionPackage)
_message_package = shape_guard(LastAssistantMessagePackage)
_activity_package = shape_guard(ActivityPackage)


def _native_evidence_facts(state: _RunState) -> NativeEvidence | None:
    """This run's unread readbacks and unknown notifications.

    Only the run's own recorded facts are projected: every unrecognized shape
    fact of :func:`_note_native_shape` — the readbacks included — becomes its
    closed unconfirmed-fact name, and every genuinely unknown notification kind
    the update pump counted becomes a bounded kind count. A run with no fact
    carries no outlet.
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


def _build_result(request: RunRequest, *, state: _RunState,
                  tools: DshToolFacts, activity: DshActivity, client: AcpClient | None, sessions: list,
                  evidence: RootTurnEvidence | None, raw_answer: str | None,
                  correction_count: int, drained: bool | None,
                  invocation_root: Path, record: dict | None = None,
                  stderr_mirror: str | None = None,
                  continuation: ContinuationFacts | None = None) -> RunResult:
    """Assemble the factual result; every field reports what actually happened."""
    stop = state.stop
    session_id = sessions[-1] if sessions else None
    identity_fields: dict = {}
    if session_id:
        identity_fields["session_id"] = session_id
    native_identity = identity_or_none(identity_fields) if identity_fields else None
    if state.status == "ok" and sessions and not stop.get("shutdown"):
        state.status = "error"
        state.reason = "native-shutdown-failed"
        state.error_text = "the native agent did not exit with a confirmed session shutdown"
    if not sessions:
        # No root session was ever opened — three honest shapes, and a missing
        # session never means a missing process: a held client's own group
        # observation, the launch wrapper's finalize evidence when its
        # bookkeeping failed after the child existed, or the one gone whose
        # spawn truly never happened.
        if client is not None:
            observed = stop.get("group_observed")
            group_state = "gone" if stop.get("shutdown") else ("alive" if observed == "alive" else "unknown")
            stop_native = StopLayer(group_state=group_state)
        elif state.spawn_failure is not None:
            spawn = state.spawn_failure
            observed = spawn.get("groupObserved")
            group_state = ("gone" if spawn.get("shutdownConfirmed")
                           else "alive" if observed == "alive" else "unknown")
            stop_native = StopLayer(group_state=group_state)
        else:
            stop_native = StopLayer(group_state="gone")
    else:
        observed = stop.get("group_observed")
        group_state = "gone" if stop.get("shutdown") else ("alive" if observed == "alive" else "unknown")
        stop_native = StopLayer(group_state=group_state)
    interrupt = InterruptEvidence(
        requested=True if state.interrupt_requested else None,
        basis=state.interrupt_basis)
    checked_buddy = CheckedBuddy()
    session_model = None
    if state.configured and state.checked is not None:
        checked = state.checked
        checked_buddy = CheckedBuddy(
            provider=CheckedValue(value=checked["provider"]) if checked["provider"] is not None else None,
            model=CheckedValue(value=checked["model"]) if checked["model"] is not None else None,
            effort=CheckedValue(value=checked["effort"]) if checked["effort"] is not None else None)
        # The session's own confirmed model readback; an unconfirmed one keeps
        # the session model unknown instead of echoing the requested value.
        session_model = checked["model"]
    # The stream is complete on its own evidence: EOF read to the end without a
    # dropped frame or an observer cut, and the opened root turn reached its
    # native end. The business verdict and the group stop are separate facts
    # and never stand in for stream evidence.
    stream_complete = bool(drained is True and sessions and state.prompt_stop_reason)
    exclude = evidence.verified_delivery() if evidence is not None else frozenset()
    verified_session_calls: frozenset[tuple[str, str]] = frozenset()
    snapshot_coverage: list[dict] = []
    if state.session_opened and request.snapshot_query is not None:
        # The mounted snapshot calls are verified against the signed ledger in
        # both directions only now, after the stream drained: a mismatch leaves
        # every mounted call unverified for the publication judge instead of
        # failing the driver.
        verified_session_calls, snapshot_coverage = verify_mounted_calls(
            request.snapshot_query, tools.snapshot_calls, tools.roots)
    tool_package = tools.finish(stream_complete and snapshot_coverage is not None, exclude_calls=exclude,
                                verified_session_calls=verified_session_calls
                                ) if state.session_opened else None
    value, completion = _value_and_completion(evidence, raw_answer,
                                              correction_count, stream_complete)
    record_failure = record.get("failure") if record else None
    from ....protocol.usage import classify_provider_rejection_code
    failure_code = record_failure.get("code") if record_failure else None
    classification = classify_provider_rejection_code(failure_code) if failure_code else "unknown"
    incomplete = (drained is not True or bool(record and record.get("truncated"))
                  or state.reason in ("invalid-native-result", "invalid-protocol", "transport-error")
                  )
    rejection_phase = ("unknown" if incomplete else
                       "during-model" if state.root_model_activity or bool(record and record.get("modelActivity"))
                       else "before-model")
    connection_facts = client.facts() if client is not None else {}
    return RunResult(
        identity=request.identity, harness="dsh",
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
        buddy=ResultBuddy(
            requested=RunBuddy(provider=request.buddy.provider,
                               model=request.buddy.model,
                               effort=request.buddy.effort),
            checked=checked_buddy,
            session_model=session_model),
        native_identity=native_identity,
        native_requests=NativeRequestsFacts(
            permission_denials=connection_facts.get("permissionDecisionCount", 0),
            unsupported_requests=connection_facts.get("deniedInteractionCount", 0),
            unsupported_methods=tuple(connection_facts.get("unsupportedMethods") or ())),
        value=value, completion_evidence=completion,
        tool_evidence=_dsh_tool_package(tool_package),
        effective_policy=_effective_policy(request, state),
        usage=_usage_package(record.get("usage")) if record else None,
        provider_rejection=(_provider_rejection_package({"code": classification, "nativeCode": failure_code,
                                        "source": "dsh/session-turn-end", "observedAt": utc_now(),
                                        "resetsAt": None, "rejectionPhase": rejection_phase})
                        if classification != "unknown" else None),
        last_assistant_message=(_message_package({
            "text": (request._redactor.redact_text(record["lastAssistant"])
                     if request._redactor is not None else record["lastAssistant"]),
            "sourceId": record.get("lastAssistantSourceId")})
                                if record and record.get("lastAssistant") else None),
        activity=(_activity_package(activity.payload())
                  if state.event_count or activity.counts["modelTurns"] else None),
        continuation=continuation,
        stop_evidence=StopEvidence(native=stop_native, interrupt=interrupt),
        evidence_refs=(*_evidence_refs(client, invocation_root, state,
                                       record=record, stderr_mirror=stderr_mirror),
                       *snapshot_coverage_refs(invocation_root, snapshot_coverage
                                               if tool_package and tool_package["streamComplete"] else None)))


def _value_and_completion(evidence: RootTurnEvidence | None,
                          raw_answer: str | None, correction_count: int,
                          stream_complete: bool) -> tuple:
    """The final value and its completion evidence, per the bound carrier."""
    if evidence is not None:
        if evidence.receipt is None:
            return None, None
        completion = CompletionEvidence(stream_end=stream_complete)
        return (RunValue(schema_status="valid",
                         parsed=_json_package(evidence.receipt["outcome"]),
                         correction_count=0),
                completion)
    if raw_answer is None:
        return None, None
    completion = CompletionEvidence(stream_end=stream_complete)
    return (RunValue(schema_status="unknown", raw=raw_answer,
                     correction_count=correction_count), completion)


def _effective_policy(request: RunRequest, state: _RunState) -> EffectivePolicy:
    """The permission's native launch configuration, reported as a fact."""
    if state.permission_mode is not None:
        requested = {"permissionMode": state.permission_mode}
        if state.scope_rows:
            requested["disabledRows"] = [row["id"] for row in state.scope_rows]
        return EffectivePolicy(
            tools=PolicyFact(requested=_json_package(requested)))
    if not state.session_opened:
        return EffectivePolicy()
    if request.permission in ("none", "web"):
        requested = {"disabledRows": [row["id"] for row in state.scope_rows]}
        return EffectivePolicy(
            tools=PolicyFact(requested=_json_package(requested)))
    return EffectivePolicy(tools=PolicyFact())


def _evidence_refs(client: AcpClient | None, invocation_root: Path, state: _RunState,
                   record: dict | None = None,
                   stderr_mirror: str | None = None) -> tuple:
    """The run's retained private evidence: refusal records and protocol facts."""
    refs: list[EvidenceRef] = []

    def retain(kind: str, name: str, value: dict) -> None:
        target = invocation_root / name
        private_json(target, value, exclusive=True)
        raw = read_bytes(target)
        refs.append(EvidenceRef(kind=kind, location=str(target), size_bytes=len(raw),
                                sha256=hashlib.sha256(raw).hexdigest()))

    if record is not None:
        # The optional record's own extracted facts: the observed model identity,
        # the per-step usage and the binding that matched them to this run. The
        # shared contract has no observed-buddy slot, so the model stays
        # this retained fact instead of a look-alike checked value.
        retain("dsh-session-record", "dsh-session-record.json", record)
    if state.native_facts:
        retain("dsh-native-facts", "dsh-native-facts.json", state.native_facts)

    if client is None:
        return tuple(refs)
    connection_facts = client.facts()

    if state.provenance is not None:
        # The accepted finish's ordered native evidence; the role reads it back
        # through the size- and hash-verified reference to build its turn record.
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


# -- discovery -------------------------------------------------------------------


def run_discovery(*, cwd: str, invocation_root: Path, native_root: Path,
                  timeout_seconds: int, cancelled: Callable[[], bool]) -> dict:
    """One no-prompt native catalog read over the same spawn and handshake.

    Discovery never sends a prompt, never mounts a session service and never
    configures a model: it creates one bare session, reads the declared model
    and effort selectors from the session's own configuration, and stops the
    owned process conservatively. Per-model effort availability and context
    windows are not exposed by this no-prompt surface and stay unknown facts.
    """
    deadline = execution_deadline(timeout_seconds)
    invocation_root = ensure_private_dir(Path(invocation_root))
    native_root = ensure_private_dir(Path(native_root))
    sessions_root = ensure_private_dir(native_root / "dsh-home" / _SESSIONS_DIRNAME)
    # Discovery carries the same uniform patch as every launch of this module —
    # its private session-record and JSON storage roots, with no tool-scope
    # rows: it never sends a prompt.
    client = _launch_agent(cwd=cwd, invocation_root=invocation_root,
                           sessions_root=sessions_root,
                           scope_rows=[], extra_env={},
                           permission_policy=PermissionPolicy())
    catalog_value: dict | None = None
    native_facts: dict = {}
    error: NativeError | None = None
    try:
        version = _initialize(client, native_facts, deadline) or "unknown"
        snapshot = _native_call(lambda: client.new_session(cwd, mcp_servers=[],
                                                           timeout=_remaining(deadline)),
                                code="session-open-failed", message="the discovery session failed")
        session_id = snapshot.get("sessionId") if isinstance(snapshot, dict) else None
        if not isinstance(session_id, str) or not session_id:
            raise NativeError("catalog-unavailable", "the native agent did not open a discovery session")
        options = snapshot.get("configOptions") if isinstance(snapshot, dict) else None
        catalog_value = (_catalog(options, version) if isinstance(options, list)
                         else _unread_catalog(options, version))
        if native_facts:
            catalog_value["warnings"].append({
                "reason": make_reason("catalog.acp-initialize-unreadable"),
                "diagnostic": native_facts})
        _close_session(client, session_id, deadline=deadline)
    except NativeError as caught:
        error = caught
    except BoardError as caught:
        error = NativeError("catalog-unavailable", str(caught.message)[:200])
    finally:
        shutdown = _stop(client)
    if error is not None:
        # The one stop fact this operation owns, measured from its own stop
        # collection, carried on the error for the outer layers: anything but
        # True is unconfirmed, unknown stays False, and a failure before any
        # process existed carries no stop fact at all. The shared controller's
        # verbatim publication of it is the remaining integration item.
        error.discovery_shutdown_confirmed = shutdown.get("shutdownConfirmed") is True
        raise error
    if not shutdown.get("shutdownConfirmed") or client.process.returncode != 0:
        failed = NativeError("native-shutdown-failed",
                             "the native agent did not exit normally with confirmed session shutdown")
        failed.discovery_shutdown_confirmed = shutdown.get("shutdownConfirmed") is True
        raise failed
    return catalog_value


def _stop(client: AcpClient) -> dict:
    """Use the owned stop sequence and retain the observed discovery stop facts."""
    shutdown = client.shutdown(drain_seconds=_DRAIN_SECONDS, settle_seconds=_SETTLE_SECONDS)
    try:
        client.process.stdout.close()
    except OSError:
        pass
    return shutdown


def _catalog(options: list, version: str) -> dict:
    """The declared selectors, projected into the catalog receipt shape."""
    providers: dict[str, dict] = {}
    efforts: list[str] = []
    for option in options:
        if not isinstance(option, dict):
            continue
        if option.get("id") == "reasoning_effort":
            efforts = [entry.get("value") for entry in (option.get("options") or [])
                       if isinstance(entry, dict) and isinstance(entry.get("value"), str)]
        if option.get("id") != "model":
            continue
        for group in option.get("options") or []:
            if not isinstance(group, dict):
                continue
            for entry in group.get("options") or []:
                if not isinstance(entry, dict) or not isinstance(entry.get("value"), str):
                    continue
                try:
                    parsed = json.loads(entry["value"])
                except ValueError:
                    continue
                if not (isinstance(parsed, list) and len(parsed) == 2
                        and all(isinstance(item, str) and item for item in parsed)):
                    continue
                provider, model_id = parsed
                bucket = providers.setdefault(provider, {
                    "provider": provider, "displayName": provider, "harness": "dsh", "models": []})
                if any(model["id"] == model_id for model in bucket["models"]):
                    continue
                bucket["models"].append({
                    "id": model_id, "name": entry.get("name") or model_id,
                    "efforts": [], "contextWindow": None, "available": True,
                    "unavailableReason": None, "inputModalities": []})
    for bucket in providers.values():
        for model in bucket["models"]:
            model["efforts"] = list(efforts)
    return _catalog_receipt(version, list(providers.values()),
                            [{"harness": "dsh", "status": "complete",
                              "accountStatus": "not-applicable"}])


def _unread_catalog(options: object, version: str) -> dict:
    """One unrecognized selector shape: the reading stays unknown, with its reason.

    The no-prompt session's configuration options were not the declared list
    shape, so nothing about this DSH's selectors was read. The receipt is never
    a complete empty catalog; the session close and the confirmed process stop
    after it are the same checks as a recognized read.
    """
    return _catalog_receipt(
        version, [],
        [{"harness": "dsh", "status": "unknown", "accountStatus": "not-applicable",
          "reason": make_reason("config-options-shape-unreadable")}])


def _catalog_receipt(version: str, providers: list, discoveries: list) -> dict:
    """The common catalog receipt with its native reading facts."""
    return {
        "source": "dsh-acp-session-config", "harness": "dsh", "harnessVersion": version,
        "discoveredAt": utc_now(), "providers": providers, "discoveries": discoveries,
        "warnings": [],
    }


prepare_run_services = None
run_delete_sessions = None
supported_request_controls = ()

__all__ = [
    "SessionServiceMount", "SessionServices",
    "check_preparation", "execution_deadline", "make_inquiry_bridge",
    "native_evidence", "prepare_run_services", "prepare_services", "prepare_session_service",
    "run", "run_delete_sessions", "run_discovery", "session_facts", "session_record_facts",
    "supported_request_controls", "validate_turn_provenance",
]
