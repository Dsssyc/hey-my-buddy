"""The one native ZCode run: a frozen request in, one factual result out.

ADR-025 step 2-B. This module is the single native execution body of the
ZCode harness: create/resume, configuration readback, subscribe/send,
settlement, close, EOF drain and the owned process hold happen exactly once
here, driven only by the frozen
:class:`~hey_my_buddy.buddy.harnesses.run_contract.RunRequest`. What differs
between the Worker turn and the fast structured call is expressed by the
request (permission, schema, continuation, services) and by the role
observer's feedback, never by a second native path.

The driver owns protocol integrity only: root/session/input/call identity and
order, signatures, the native configuration readback, tool/activity/usage/
provider rejection facts and the two-layer stop evidence. Unknown legal events and
tool facts are normalized and retained first, then handed to the role
observer, which answers continue, stop or one correction; the driver executes
that feedback on the same app-server process and the same total deadline and
reports the correction count. It never re-assembles a task brief and never
decides whether an unknown event or a tool fact fails the run.

Model discovery (:func:`run_discovery`) is a separate no-prompt metadata
operation that reuses the same spawn and handshake primitives; it never
masquerades as a model run. The controller supplies the shared live endpoint
through this run's narrow session services.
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
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping

from ....errors import BoardError
from ....protocol.remote_redaction import redact_remote_message
from ....protocol.reasons import reason as make_reason
from ....json_codec import canonical_json, decode_strict_json
from ....private_dirs import ensure_private_dir
from ....paths import native_path
from ....private_files import read_bytes
from ...roles.snapshot_mcp import MCP_READY_NAME
from ...roles.turn_io import private_json
from ...roles.attention import AttentionRecorder
from ..snapshot_mount import selection_delivery, snapshot_coverage_refs, stdio_mcp_entry, stdio_tool_names, verify_mounted_calls
from ..version import VersionShutdownError, probe_version
from ..base import BoundSessionServices, ProcessHandle
from ..input_admission import admission_error
from ....protocol.input_failure import is_input_too_large
from ....protocol.session_reader import PRIOR_SESSION_TOOL_NAMES
from ....protocol.owned_process import WindowsCommandLineTooLong, WorkingDirectoryRejected, owned_popen
from ....protocol.internal_models import OptionalFrozenJsonAt
from ..native_support import (
    CancelFlag,
    ObserverInterrupt,
    buddy_spec,
    execution_deadline,
    halt_owned_session,
    identity_or_none,
    shape_guard,
    utc_now,
)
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
    NativeEvidence,
    NativeRequestsFacts,
    ProviderRejectionPackage,
    UnknownEvents,
    UsagePackage,
    ToolEvidencePackage,
    NativeErrorRecord,
    LastAssistantMessagePackage,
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
    fold_unknown_events,
    unknown_event_name,
    unsupported_method_names,
)
from .config import (active_builtin_provider_path, cli_command, launch, load_runtime_preferences,
                     provider_access_types, provider_paths)
from ..inquiry_bridge import InquiryBridge
from .inquiry import NativeInquiry
from ..session_receipts import ReceiptError
from ..c_two_live import CTwoLiveEndpoint
from ....protocol.activity import ActivityPublisher, MAX_SESSION_ID
from .protocol import (
    ActivityProjection,
    NATIVE_EVENT_TYPES,
    NATIVE_NOTIFICATION_METHODS,
    NativeConnection,
    NativeError,
    NativeRpcError,
    RootTurnEvidence,
    ZcodeAttemptUsage,
    combined_usage,
    provider_rejection,
    native_turn_failure,
)
from .tool_evidence import ZcodeToolFacts, carries_tool_marker as _carries_tool_marker
from .session_content import ZcodeSessionProjector
from ..session_record import SessionRecord
from ....harness_selection import environment_for

_END_FACTS_FILE = "run-end-facts.json"
_NATIVE_STDERR_FILE = "native.stderr.log"
_MCP_READY_TIMEOUT = 10.0
_MCP_STARTUP_GRACE = 0.5
_MCP_READY_POLL_INTERVAL = 0.02


def _model_settings(snapshot: dict) -> dict:
    settings = snapshot.get("settings")
    model = settings.get("model") if isinstance(settings, dict) else None
    return model if isinstance(model, dict) else {}


def selected(snapshot: dict) -> dict:
    value = _model_settings(snapshot).get("current")
    value = value if isinstance(value, dict) else {}
    options = value.get("options")
    options = options if isinstance(options, dict) else {}
    result = {}
    for name, item in (("provider", value.get("providerId")), ("model", value.get("modelId")),
                       ("effort", options.get("reasoningLevel"))):
        result[name] = item if isinstance(item, str) and item.strip() else None
    return result


def _readable_ref(row: object) -> bool:
    """One catalog row is comparable only when its provider/model ref is readable."""
    return (isinstance(row, dict) and isinstance(row.get("ref"), dict)
            and all(isinstance(row["ref"].get(key), str) and row["ref"][key].strip()
                    for key in ("providerId", "modelId")))


def configure_mode(connection: NativeConnection, session_id: str, mode: str) -> None:
    """Set this resumed turn's native mode and retain an unreadable readback."""
    snapshot = connection.call("session/setMode", {"sessionId": session_id, "mode": mode})
    session = snapshot.get("session")
    returned_id = session.get("sessionId") if isinstance(session, dict) else None
    if isinstance(returned_id, str) and returned_id != session_id:
        raise NativeError("wrong-native-session", "native mode readback belongs to another session")
    settings = snapshot.get("settings")
    setting = settings.get("mode") if isinstance(settings, dict) else None
    actual = setting.get("current") if isinstance(setting, dict) else None
    # Native mode.current reports the underlying permission mode. plan is a
    # separate tool restriction and is never confirmed by that readback; no
    # shared permission requests it any more, so only the deliberate mode
    # probe reaches this branch.
    if mode == "plan" or not isinstance(actual, str) or not actual.strip():
        connection.on_unconfirmed("permission-mode-readback")
    elif actual != mode:
        raise NativeError("configuration-mismatch", "native ZCode did not retain the requested permission mode")


def configure_session(connection: NativeConnection, snapshot: dict, spec: dict) -> dict:
    session_id = snapshot["session"]["sessionId"]
    # spec is the frozen request's own selection: blank or non-string values
    # were refused when the RunRequest was built, so nothing is re-checked here.
    provider, model, effort = spec["provider"], spec["model"], spec["effort"]
    choices = _model_settings(snapshot).get("available")
    rows = choices if isinstance(choices, list) else []
    catalog_known = isinstance(choices, list) and all(_readable_ref(x) for x in rows)
    row = next((x for x in rows if _readable_ref(x)
                and x["ref"] == {"providerId": provider, "modelId": model}), None)
    if catalog_known and row is None:
        raise NativeError("buddy-unavailable", "the requested ZCode provider/model is not in the native available catalog")
    reasoning = row.get("reasoning") if row is not None else None
    levels = reasoning.get("levels") if isinstance(reasoning, dict) else None
    efforts_known = isinstance(levels, list) and all(isinstance(x, dict) and isinstance(x.get("value"), str) for x in levels)
    efforts = [x["value"] for x in levels] if efforts_known else []
    if efforts_known and effort not in efforts:
        raise NativeError("invalid-buddy", "the requested reasoning effort is not supported by this native model")
    if not catalog_known or not efforts_known:
        connection.on_unconfirmed("model-catalog")
    selection = {"providerId": provider, "modelId": model, "options": {"reasoningLevel": effort}}
    snapshot = connection.call("session/setModel", {"sessionId": session_id, "model": selection, "persistAsWorkspaceLastUsed": False})
    snapshot = connection.call("session/setThoughtLevel", {"sessionId": session_id, "thoughtLevel": effort, "persistAsWorkspaceLastUsed": False})
    actual = selected(snapshot)
    expected = {"provider": provider, "model": model, "effort": effort}
    settings = snapshot.get("settings")
    thought = settings.get("thoughtLevel") if isinstance(settings, dict) else None
    thought = thought.get("current") if isinstance(thought, dict) else None
    thought = thought if isinstance(thought, str) and thought.strip() else None
    if (any(value is not None and value != expected[key] for key, value in actual.items())
            or thought is not None and thought != effort):
        raise NativeError("buddy-mismatch", "native ZCode did not retain the requested model and reasoning settings")
    if any(item is None for item in actual.values()) or thought is None:
        connection.on_unconfirmed("buddy-readback")
    if thought != actual["effort"]:
        actual["effort"] = None
    return actual


def catalog(snapshot: dict, access: dict, version: str) -> dict:
    providers: dict[str, dict] = {}
    missing_effort = False
    models = _model_settings(snapshot).get("available")
    incomplete = not isinstance(models, list)
    for model in models if isinstance(models, list) else []:
        if not isinstance(model, dict):
            incomplete = True
            continue
        ref = model.get("ref")
        if not isinstance(ref, dict):
            incomplete = True
            continue
        provider = ref.get("providerId")
        if any(not isinstance(ref.get(key), str) or not ref[key].strip() for key in ("providerId", "modelId")):
            incomplete = True
            continue
        reasoning = model.get("reasoning")
        levels = reasoning.get("levels") if isinstance(reasoning, dict) else None
        if not isinstance(levels, list):
            incomplete = True
            continue
        efforts = [x["value"] for x in levels
                   if isinstance(x, dict) and isinstance(x.get("value"), str) and x["value"].strip()]
        if not efforts:
            missing_effort = True
            continue
        entry = providers.setdefault(provider, {"provider": provider, "displayName": model.get("providerLabel") or provider,
                                                 "harness": "zcode", "accessType": access.get(provider, "unknown"), "models": []})
        properties = model.get("properties")
        formats = properties.get("inputFormat") if isinstance(properties, dict) else None
        formats = formats if isinstance(formats, dict) else {}
        entry["models"].append({"id": ref["modelId"], "name": model.get("label") or ref["modelId"],
                                "efforts": efforts,
                                "contextWindow": model.get("contextWindow"), "available": True,
                                "inputModalities": [name for name in ("text", "image", "audio", "video", "pdf")
                                                    if formats.get("supports" + name.capitalize()) is True]})
    warnings = ([{"reason": make_reason("catalog.effort-directory-omitted")}] if missing_effort else [])
    if incomplete:
        warnings.append({"reason": make_reason("catalog.model-shape-unreadable")})
    return {"source": "zcode-native-app-server", "harness": "zcode", "harnessVersion": version,
            "discoveredAt": datetime.now(timezone.utc).isoformat(), "providers": list(providers.values()),
            "discoveries": [{"harness": "zcode", "status": "unknown" if incomplete else "complete", "accountStatus": "not-applicable",
                             **({"reason": make_reason("catalog.model-shape-unreadable")} if incomplete else {})}],
            "warnings": warnings}


# -- the role-facing service binding -------------------------------------------


@dataclasses.dataclass(frozen=True)
class SessionServiceMount:
    """The mechanical, process-free binding of one run's session service.

    Everything here is derived without starting anything: the private MCP
    server name and the fully qualified session tool names from the attempt
    identity, the signing key, the bridge configuration the MCP carrier reads
    and the ``session/create`` mount description. The completion business
    contract, the tool texts and which tool plays which part arrive as the
    caller's own narrow materials — this harness mounts and verifies them, it
    never decides them. The role keeps its task prompt text against these
    exact names and puts the assembled input into ``RunRequest.input_text``;
    the driver mounts this same service and verifies the call evidence
    against it.
    """

    server_name: str
    finish_tool: str
    answer_tool: str | None
    bare_tools: tuple[str, ...]
    bridge: dict
    mcp_servers: tuple[dict, ...]
    input_id: str
    bridge_config_path: str
    #: The mounted tools' own contracts (``{"name": …, "inputSchema": …}``),
    #: exactly the tools the MCP carrier publishes for this run; the driver
    #: checks the run's requested output schema against the completion tool's
    #: contract and the refusal-envelope verification set against the full
    #: mounted names.
    tool_contracts: tuple[dict, ...] = ()
    prior_session_tools: tuple[str, ...] = ()


@dataclasses.dataclass(frozen=True)
class SessionServices:
    """The role-held service instance of one micro task run (the seam's ``services``).

    The driver sees only this narrow binding: the mechanical mount, the role's
    outcome validator for finish-receipt verification, the inquiry bridge
    credentials (``None`` when this run carries no inquiry channel) and the
    controller-owned live endpoint and the native stderr log. No board client,
    database handle, execution context or credential file travels in it.
    """

    mount: SessionServiceMount
    validate_outcome: Callable[[object], str | None]
    inquiry: dict | None = None
    live: CTwoLiveEndpoint | None = None
    native_stderr: str | None = None


def prepare_session_service(*, invocation_root: Path, identity: dict, input_sha256: str,
                            attention_path: Path, session_tools: list[dict] | tuple[dict, ...],
                            completion_tool: str, inquiry: dict | None = None,
                            inquiry_tools: tuple[str, ...] = (),
                            delegation_authority: bool = False,
                            prior_sessions: list[dict] | None = None) -> SessionServiceMount:
    """Prepare one run's session-service mount; no process is started.

    The naming is the mechanical rule the native driver and the role share: one
    private MCP server per attempt, whose bare session tools become the fully
    qualified native names the micro task prompt cites. The caller — the role —
    supplies this run's own narrow materials: the session tools exactly as the
    MCP carrier publishes them (name and input schema each), which of them is
    the completion tool, and which carry the inquiry channel. The bridge
    configuration (attempt identity, turn-input hash, signing key, attention
    and journal paths) is published once here; the MCP carrier and the driver's
    receipt verification read the same values. Nothing here knows the Worker
    contract or any role's business rules.
    """
    root = ensure_private_dir(Path(invocation_root))
    server_name = "hey_my_buddy_" + hashlib.sha256(identity["attemptId"].encode()).hexdigest()[:16]
    qualified = {tool["name"]: f"mcp__{server_name}__{tool['name']}" for tool in session_tools}
    if completion_tool not in qualified:
        raise BoardError("INVALID_ARGUMENT",
                         "the completion tool must be one of this run's mounted session tools")
    finish_tool = qualified[completion_tool]
    inquiry_names = {name: qualified[name] for name in inquiry_tools} if inquiry is not None else {}
    has_inquiry = inquiry is not None
    bridge = {"identity": dict(identity), "inputSha256": input_sha256, "key": secrets.token_hex(32),
              "attentionPath": str(attention_path), "delegationAuthority": delegation_authority,
              "toolNames": [tool["name"] for tool in session_tools],
              "finishAcceptedPath": str(root / "finish-accepted.json")}
    if has_inquiry:
        # The MCP tools only read this journal; every record in it is written
        # by the driver after root-turn evidence verified.
        bridge["inquiryJournalPath"] = inquiry["resultsPath"]
    if prior_sessions:
        bridge["priorSessions"] = prior_sessions
    bridge_path = root / "finish-bridge.json"
    private_json(bridge_path, bridge, exclusive=True)
    mcp = [{"name": server_name, "command": sys.executable,
            "args": ["-m", "hey_my_buddy.buddy.roles.session_mcp", "--config", str(bridge_path)],
            "env": [{"name": "PYTHONPATH", "value": os.environ["PYTHONPATH"]}] if os.environ.get("PYTHONPATH") else [],
            "isolation": "session", "protocolVersion": "legacy"}]
    input_id = "hey-my-buddy-" + hashlib.sha256(canonical_json(identity).encode()).hexdigest()
    return SessionServiceMount(
        server_name=server_name, finish_tool=finish_tool,
        answer_tool=inquiry_names.get("hey_my_buddy_answer_inquiry"),
        bare_tools=tuple(tool["name"] for tool in session_tools),
        bridge=bridge, mcp_servers=tuple(mcp), input_id=input_id, bridge_config_path=str(bridge_path),
        tool_contracts=tuple({"name": tool["name"], "inputSchema": tool["inputSchema"]}
                             for tool in session_tools),
        prior_session_tools=tuple(qualified[name] for name in PRIOR_SESSION_TOOL_NAMES) if prior_sessions else ())


# -- the normalized facts the role observer sees ---------------------------------


def _inquiry_event_metadata(message: dict) -> dict:
    params = message.get("params") if isinstance(message, dict) else None
    method = message.get("method") if isinstance(message, dict) else None
    kind = params.get("type") if isinstance(params, dict) else None
    if method == "state.updated":
        kind = f"state:{str((params or {}).get('reason'))[:40]}"
    data = (params or {}).get("payload") if isinstance(params, dict) else None
    return {"kind": kind or method or "event",
            "toolName": data.get("toolName") if isinstance(data, dict) else None}


def make_inquiry_bridge(*, identity: dict, journal_path: str,
                        attention_path: str | None = None,
                        live: CTwoLiveEndpoint | None = None, redactor=None) -> InquiryBridge:
    return InquiryBridge(identity=identity, journal_path=journal_path,
                         attention_path=attention_path, live=live, error_factory=NativeError, redactor=redactor,
                         event_metadata=_inquiry_event_metadata, delivery_mode="realtime", checkpoint_tool=None)


def check_preparation(spec: dict, environment: dict) -> None:
    """Confirm the native command and required installed built-in file location."""
    try:
        command = cli_command(environment)
        provider_paths(environment, command)
    except NativeError as error:
        raise BoardError("HARNESS_UNAVAILABLE", str(error), harness="zcode") from None


def prepare_services(*, invocation_root: Path, identity: dict, input_sha256: str,
                     attention_path: Path, session_tools, completion_tool: str,
                     validate_outcome, inquiry: dict | None, inquiry_tools: tuple[str, ...],
                     native_stderr: str, delegation_authority: bool = False,
                     prior_sessions: list[dict] | None = None) -> BoundSessionServices:
    """Expose only the binding the role actually consumes, without a process."""
    mount = prepare_session_service(
        invocation_root=invocation_root, identity=identity, input_sha256=input_sha256,
        attention_path=attention_path, session_tools=session_tools, completion_tool=completion_tool,
        inquiry=inquiry, inquiry_tools=inquiry_tools,
        delegation_authority=delegation_authority, prior_sessions=prior_sessions)
    return BoundSessionServices(
        description=SessionService(
            tool_names=tuple(f"mcp__{mount.server_name}__{name}" for name in mount.bare_tools)),
        completion_tool=mount.finish_tool, checkpoint_tool=None,
        answer_tool=mount.answer_tool,
        prior_session_tools=mount.prior_session_tools,
        services=SessionServices(mount=mount, validate_outcome=validate_outcome, inquiry=inquiry,
                                 native_stderr=native_stderr))


def session_facts(native_root: Path, session_id: str | None) -> dict:
    """Report native storage and binding existence; the role decides reuse."""
    binding = native_root / (hashlib.sha256(session_id.encode()).hexdigest() + ".json") if session_id else None
    return {
        "harness": "zcode", "sessionId": session_id, "captured": session_id is not None,
        "storageScope": "task-private", "storageOwner": "hey-my-buddy-micro-task",
        "nativeAppVisibility": "not-listed-in-native-app",
        "bindingPresent": binding is not None and native_path(binding).is_file(),
        "note": (
            "the root session is stored in this micro task's private ZCode native root (ZCODE_SESSION_DB_PATH/"
            "ZCODE_STORAGE_DIR); the installed ZCode app lists only sessions in its own user home, so the "
            "checkable entrypoint is this attempt's activity, tool summary and fixed artifacts"),
    }


def validate_turn_provenance(record: dict) -> str | None:
    p = record.get("provenance") or {}
    expected = {"harness": "zcode", "tool": "hey_my_buddy_finish_turn", "turnEnd": "completed",
                "rootSessionMatched": True, "receiptVerified": True, "toolResultSuccess": True,
                "toolResultTruncated": False, "turnResultType": "success", "settlement": "session-closed"}
    if not isinstance(p, dict) or any(type(p.get(k)) is not type(v) or p.get(k) != v for k, v in expected.items()):
        return "the ZCode turn lacks its native tool and session-close evidence"
    if p.get("nativeSessionId") != record.get("sessionId"):
        return "the ZCode native root session does not match the turn record"
    for key in ("inputId", "nativeTurnId", "toolCallId", "receiptId"):
        if not isinstance(p.get(key), str) or not p[key]:
            return f"the ZCode turn lacks {key}"
    identity = {key: record.get(key) for key in ("taskId", "attemptId", "generation", "turnId")}
    expected_input = "hey-my-buddy-" + hashlib.sha256(canonical_json(identity).encode()).hexdigest()
    if p["inputId"] != expected_input:
        return "the ZCode native input does not match the authorized attempt"
    for keys in (("turnStartSeq", "toolCallSeq", "toolResultSeq", "turnEndSeq"),
                 ("turnCompletedOrdinal", "promptCompletedOrdinal", "sessionCloseOrdinal")):
        values = [p.get(k) for k in keys]
        if any(type(v) is not int or v < 0 for v in values) or any(a >= b for a, b in zip(values, values[1:])):
            return "the ZCode native evidence is out of order"
    mode, previous = record.get("resumeMode"), record.get("previousSessionId")
    if mode == "native-session" and record.get("sessionId") == previous and previous:
        return None
    if mode == "initial" and previous is None:
        return None
    if mode == "reconstructed-new-session" and (
        previous is None or isinstance(previous, str) and previous.strip() and record.get("sessionId") != previous
    ):
        return None
    return "the ZCode native resume identity is invalid"


class _RunFacts:
    """The cumulative, normalized facts of one run, as the observer sees them."""

    def __init__(self):
        self.model_responded = False
        self.unknown_counts: dict[str, int] = {}
        self.unconfirmed: list[str] = []
        self.markers = 0
        self.denied: list[dict] = []
        self.unsupported: list[dict] = []

    def note_unknown(self, label: object) -> None:
        fold_unknown_events(self.unknown_counts, unknown_event_name(label))

    def mapping(self, *, tool_calls: int, settled: bool, raw_answer: str | None,
                session_tool_calls: int = 0, read_tool_violations: int = 0) -> dict:
        return {
            "settled": settled,
            "rawAnswer": raw_answer,
            "modelResponded": self.model_responded,
            "toolCalls": tool_calls,
            "sessionToolCalls": session_tool_calls, "readToolViolations": read_tool_violations,
            "toolMarkerFrames": self.markers,
            "unknownEvents": {"countsByType": dict(self.unknown_counts),
                              "total": sum(self.unknown_counts.values())},
            "deniedInteractions": len(self.denied),
        }


#: Native notification methods the protocol knows at every phase.
#: ``session/event`` kinds that are known before the root input is admitted.
_PRE_ADMITTED_KINDS = NATIVE_EVENT_TYPES & {
    "session.created", "session.resumed", "session.updated", "session.titleUpdated", "session.closed",
}
#: ``session/event`` kinds that are known inside an admitted turn: the model
#: stream families, the turn lifecycle and the tool/permission envelopes. The
#: kinds are facts of the native protocol; whether one is allowed is judged
#: from the retained facts, never here.
_ADMITTED_KINDS = NATIVE_EVENT_TYPES


class _Classifier:
    """Normalize unknown legal events and tool markers into retained facts.

    Classification only: nothing here fails the run. The retained counts reach
    the role observer, which decides; the driver-fatal protocol checks live in
    the session-scoped evidence objects.
    """

    def __init__(self, facts: _RunFacts):
        self.facts = facts
        self.admitted = False

    def observe(self, message: dict) -> bool:
        """Fold one notification in; return whether a new fact appeared."""
        facts = self.facts
        if _carries_tool_marker(message):
            facts.markers += 1
            return True
        method = message.get("method")
        if not isinstance(method, str) or method not in NATIVE_NOTIFICATION_METHODS:
            facts.note_unknown(method if isinstance(method, str) else "unknown-method")
            return True
        if method == "session/event":
            params = message.get("params")
            kind = params.get("type") if isinstance(params, dict) else None
            known = _ADMITTED_KINDS if self.admitted else _PRE_ADMITTED_KINDS
            if not isinstance(kind, str) or kind not in known:
                facts.note_unknown(kind if isinstance(kind, str) else "unknown-event")
                return True
        return False


class NoToolProtocol:
    """The no-tool session's protocol checks, without the policy that moved to the role.

    This keeps the driver-owned guarantees of the no-tool
    observer: canonical event order, foreign-session refusal, the admitted turn's identity, a bounded
    successful completion and a settlement that follows it. What used to raise
    for tool markers and unknown events is now a retained fact for the role
    observer; the raw answer and the canonical event count are recorded facts
    of the run.
    """

    SESSION_EVENTS = _PRE_ADMITTED_KINDS

    def __init__(self, session_id: str, tools: ZcodeToolFacts | None = None, *, submits_decision: bool = False,
                 on_unknown: Callable[[str], None] = lambda _label: None):
        self.session_id = session_id
        self.tools = tools
        self.submits_decision = submits_decision
        self.on_unknown = on_unknown
        self.last_seq = -1
        self.events = 0
        self.turn_ids: set[str] = set()
        self.input_id: str | None = None
        self.turn_id: str | None = None
        self.completed = False
        self.settled = False
        self.raw_answer = None

    def start_prompt(self, input_id: str) -> None:
        if self.input_id is not None and not self.settled:
            raise NativeError("invalid-protocol", "a new no-tool input requires a settled turn")
        self.input_id = input_id
        self.turn_id = None
        self.completed = False
        self.settled = False
        self.raw_answer = None

    def observe(self, message: dict, _ordinal: int) -> None:
        method, params = message.get("method"), message.get("params")
        if method in ("computer-use/operation-event", "v4/telemetry/event"):
            return
        if not isinstance(params, dict):
            self.on_unknown("notification-parameters-unrecognized")
            if method in ("session/event", "state.updated"):
                raise NativeError("invalid-protocol", "native lifecycle notification has no identity parameters")
            return
        if method in ('startup/storageState', 'process/mcpTelemetry', 'process/mcpResourceSamples',
                      'process/resourceSample', 'session/lifecycle/changed',
                      'v4/conversation/contextCompositionChanged', 'v4/telemetry/model-request-metrics'):
            return
        if method == "session/event":
            kind = params.get("type")
            if params.get("sessionId") != self.session_id:
                raise NativeError("invalid-protocol", "foreign session event in a no-tool call")
            seq = params.get("seq")
            if type(seq) is not int or seq <= self.last_seq:
                raise NativeError("invalid-protocol", "no-tool native event order is invalid")
            self.last_seq = seq
            self.events += 1
            data = params.get("payload")
            if not isinstance(data, dict):
                self.on_unknown("event-payload-unrecognized")
                data = {}
            if kind in self.SESSION_EVENTS:
                return
            if kind == "turn.started":
                turn_id = params.get("turnId")
                if (self.input_id is None or self.turn_id is not None or data.get("inputId") != self.input_id
                        or not isinstance(turn_id, str) or not turn_id or turn_id in self.turn_ids):
                    raise NativeError("wrong-native-turn", "no-tool turn identity differs")
                self.turn_id = turn_id
                self.turn_ids.add(turn_id)
                if self.tools is not None:
                    # The trusted root identity comes only from this verified
                    # canonical turn start, never from the observed events.
                    self.tools.add_root(self.session_id, self.turn_id)
            elif not self.turn_id or params.get("turnId") != self.turn_id:
                raise NativeError("wrong-native-turn", "no-tool event differs from the admitted turn")
            elif kind == "turn.failed":
                raise native_turn_failure(data)
            elif kind == "turn.completed":
                if self.completed or data.get("inputId") != self.input_id:
                    raise NativeError("wrong-native-turn", "no-tool completion differs from the admitted input or is duplicate")
                if data.get("resultType") != "success":
                    raise NativeError("native-turn-failed", "no-tool native turn did not complete successfully")
                self.raw_answer = data.get("response")
                if isinstance(self.raw_answer, str) and len(self.raw_answer.encode()) > 65536:
                    raise NativeError("invalid-native-result", "native answer exceeds the byte limit")
                if not isinstance(self.raw_answer, str):
                    if not (self.submits_decision and self.raw_answer is None):
                        self.on_unknown("final-answer-unrecognized")
                    self.raw_answer = None
                self.completed = True
        elif method == "state.updated":
            if params.get("sessionId") not in (None, self.session_id):
                raise NativeError("invalid-protocol", "foreign no-tool state event")
            if params.get("reason") == "prompt_failed":
                raise NativeError("native-turn-failed", "no-tool prompt failed")
            if params.get("reason") == "prompt_completed":
                if not self.completed or self.settled:
                    raise NativeError("invalid-protocol", "no-tool settlement lacks a completed turn")
                self.settled = True


# -- the run state and the spawn primitives --------------------------------------


@dataclasses.dataclass
class _RunState:
    """The run's own end facts, recorded per stage as it actually happened.

    ``session_opened``, ``configured`` and ``completion_ordinal`` carry what
    the run really reached: a result never claims an effective policy before a
    session was opened, never lists configuration checks before the readback
    returned them (including unknown fields), and never reports a completed native outcome without an
    observed completion.
    """
    status: str = "error"
    reason: str | None = None
    error_text: str | None = None
    working_directory_rejection: WorkingDirectoryRejection | None = None
    native_error: dict | None = None
    provider_rejection: dict | None = None
    root_model_activity: bool = False
    native_request_sent: bool | None = False
    correction_count: int = 0
    native_admission_error: dict | None = None
    initial_request_attempted: bool = False
    shutdown: bool = False
    exit_code: int | None = None
    interrupted: bool = False
    observer_stopped: bool = False
    session_opened: bool = False
    configured: bool = False
    create_params: dict | None = None
    completion_ordinal: int | None = None
    escalated: bool = False
    inquiry: dict | None = None
    attention: dict | None = None
    token_usage: dict | None = None
    runtime_preferences: dict | None = None
    last_assistant_message: dict | None = None
    drain_error: tuple[str, str] | None = None

    def note_drain_error(self, error: NativeError) -> None:
        if self.drain_error is None:
            self.drain_error = (error.code, str(error))
        if self.status == "ok":
            self.status = "error"
            self.reason = error.code
            self.error_text = str(error)


@dataclasses.dataclass
class _Spawn:
    process: subprocess.Popen
    handle: ProcessHandle
    connection: NativeConnection
    command: list[str]
    version: str | None


def _spawn_app_server(*, cwd: str, invocation_root: Path, native_root: Path, deadline: float,
                      cancel: CancelFlag, stderr_path: Path, no_tools: bool,
                      owned: list | None = None) -> _Spawn:
    """Spawn the one owned app-server, ready for the native handshake.

    The handshake itself (``runtime/capabilities``) stays with the caller: a
    failure there must flow through the run's own stop collection like every
    other native failure, so the owned group is never left unwatched. The
    moment ``owned_popen`` succeeds this helper is the only holder: it records
    the handle on ``owned`` and, if anything fails before the connection
    exists, it stops what it started itself and reports those stop facts.
    Failures inside ``owned_popen`` carry creation/cleanup evidence before
    registration, including a suspended child whose stop remains unknown.
    """
    root = ensure_private_dir(native_root)
    incoming = dict(environment_for())
    command, environment = launch(incoming)
    private = ensure_private_dir(invocation_root)
    if incoming.get("HMB_DEV_SOURCE") == "1" and "HMB_ZCODE_TEST_CASE" in incoming:
        environment["HMB_ZCODE_TEST_CASE"] = incoming["HMB_ZCODE_TEST_CASE"]
    bundled, personal = provider_paths(environment, command)
    builtin = active_builtin_provider_path(environment, command, bundled)
    preferences = load_runtime_preferences(environment)
    # Pass both the active built-in file (including runtime-synced revisions) and
    # the native personal config path so zcode.cjs uses them read-only without
    # redirecting into an unversioned 0.0.0-dev cache.
    environment.update({"ZCODE_BUILTIN_PROVIDER_CONFIG_FILE": str(builtin),
                        **({"ZCODE_PERSONAL_PROVIDER_CONFIG_FILE": str(personal)} if personal is not None else {}),
                        "ZCODE_STORAGE_DIR": str(root / "storage"), "ZCODE_SESSION_DB_PATH": str(root / "sessions.sqlite"),
                        "ZCODE_LOG_DIR": str(private / "native-logs"), "ZCODE_LOG_CONSOLE": "0"})
    version = probe_version(command, environment, cwd=cwd, deadline=deadline, owned=owned)
    fd = os.open(native_path(stderr_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    process = None
    try:
        try:
            try:
                process = owned_popen([*command, "app-server", "--cwd", cwd], env=environment,
                                      cwd=cwd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=fd,
                                      start_new_session=True, close_fds=True)
            except BaseException as error:
                evidence = error.owned_popen_evidence
                if owned is not None:
                    owned[:] = [{"created": evidence.created, "shutdown": evidence.shutdown_confirmed,
                                 "exit_code": evidence.exit_code}]
                if isinstance(error, WindowsCommandLineTooLong):
                    raise NativeError(error.code, str(error)) from None
                if isinstance(error, OSError):
                    raise NativeError("harness-unavailable", "The selected ZCode executable could not start") from None
                raise
            # Take the actual process/group handle before releasing the stderr
            # descriptor: descriptor cleanup can fail after successful creation.
            handle = ProcessHandle(process, stop_channel="stdin", log_paths={})
            if owned is not None:
                owned[:] = [handle]
        finally:
            os.close(fd)
        connection = NativeConnection(process, deadline, cancel, no_tools=no_tools, runtime_preferences=preferences)
    except BaseException:
        # Every failure after creation, including fd close and connection setup,
        # follows the same owned-group stop. A failed stop observation leaves the
        # actual handle registered, never the initial no-child receipt.
        if process is not None:
            try:
                shutdown, _escalated = halt_owned_session(handle, time.monotonic() + 5.0)
                if owned is not None:
                    owned[:] = [{"created": True, "shutdown": shutdown,
                                 "exit_code": process.returncode}]
            finally:
                process.stdout.close()
        raise
    return _Spawn(process=process, handle=handle, connection=connection, command=command, version=version)


def _stop_native(spawn: _Spawn, deadline: float) -> tuple[bool, bool]:
    """Stop the run's owned app-server through the shared halt primitive."""
    return halt_owned_session(spawn.handle, deadline)


def _project_session(session: ZcodeSessionProjector | None, state: _RunState, message: dict) -> None:
    if session is not None:
        session.record.project(session.observe_notification, message)


def _drain(connection: NativeConnection, tools: ZcodeToolFacts, classifier: _Classifier,
           protocol, facts: _RunFacts, state: _RunState,
           notify: Callable[..., RunFeedback], session: ZcodeSessionProjector | None,
           explain_terminal: Callable[[dict], bool] | None = None) -> bool:
    """Keep every stopped stream frame, even after an earlier failure.

    The order of every frame is the run's own: projection first, then
    classification, then the role's answer to the retained facts — its stop,
    not the driver's scope reading, is what marks the stream incomplete — and
    only then the protocol layer's own settlement checks, which keep their
    established codes. An unclaimed response after settlement or a frame that
    cannot be recorded stays a protocol failure of the settlement itself.
    Late interactions become facts. Whether any recorded call was allowed is judged
    only by the blackboard, never here.
    """
    complete = True

    def failed(error: NativeError):
        nonlocal complete
        complete = False
        state.note_drain_error(error)

    while True:
        try:
            message = connection.messages.get(timeout=1)
        except queue.Empty:
            failed(NativeError("invalid-protocol", "the native stream ended without EOF"))
            return False
        if message is None:
            return complete
        if isinstance(message, NativeError):
            failed(message)
            continue
        try:
            # Projection precedes rejection, and a failed frame never prevents
            # the following frames from being projected too.
            tools.observe(message)
            _project_session(session, state, message)
            explained = explain_terminal is not None and explain_terminal(message)
            changed = explained or classifier.observe(message)
            if changed:
                # The retained fact goes to the role before any protocol
                # check of this frame runs; only the observer's stop ends
                # the stream.
                try:
                    notify()
                except ObserverInterrupt:
                    raise NativeError(
                        "observer-interrupt",
                        "the role observer stopped the run during the EOF drain") from None
            protocol.observe(message, 0)
            if "id" in message and "method" in message:
                # The stopped process cannot receive a reply; retain only the
                # interaction fact, which carries no result attribution.
                facts.note_unknown("interaction-after-settlement")
                try:
                    notify()
                except ObserverInterrupt:
                    raise NativeError("observer-interrupt", "the role observer stopped the EOF drain") from None
                continue
            if "id" in message:
                raise NativeError("invalid-protocol", "unclaimed native response after settlement")
        except (NativeError, ReceiptError) as error:
            failed(error)
        except (TypeError, ValueError, KeyError, AttributeError, RecursionError, BoardError):
            tools.evidence.observe_incomplete("zcode", {})
            failed(NativeError("invalid-protocol", "a native frame could not be recorded"))


def _bridge_identity(request: RunRequest) -> dict:
    return {"taskId": request.identity.task_id, "attemptId": request.identity.attempt_id,
            "generation": request.identity.generation, "turnId": request.identity.turn_id}


def _continuation_of(request: RunRequest) -> tuple[str, str | None]:
    continuation = request.continuation
    if continuation is None:
        return "initial", None
    # previous_session_id is null or a nonblank string by the RunContinuation
    # boundary; a native-session resume further required it at construction.
    return continuation.mode, continuation.previous_session_id


def _checked_root_session(snapshot: dict, cwd: str, *, previous: str | None, mode: str,
                          require_interactive: bool) -> str:
    session = snapshot.get("session") or {}
    session_id = session.get("sessionId")
    if (not isinstance(session_id, str) or not session_id or session.get("parentSessionId")
            or require_interactive and session.get("sessionKind") not in (None, "interactive")):
        raise NativeError("wrong-native-session", "ZCode did not create or restore a root session")
    if len(session_id) > MAX_SESSION_ID:
        raise NativeError("invalid-protocol", "ZCode root session identity exceeds the activity bound")
    if mode == "native-session" and session_id != previous:
        raise NativeError("wrong-native-session", "ZCode resumed a different native session")
    if mode == "reconstructed-new-session" and session_id == previous:
        raise NativeError("wrong-native-session", "ZCode reused the previous session instead of creating the requested new root")
    native_cwd = (session.get("workspace") or {}).get("workspacePath")
    if not native_cwd or Path(native_cwd).resolve() != Path(cwd).resolve():
        raise NativeError("wrong-native-workspace", "ZCode session checkout does not match the allocated workspace")
    return session_id


def _open_root(connection: NativeConnection, workspace: dict, *, create_params: dict,
               resume: str | None = None) -> dict:
    """The one create/resume site: open this run's root native session."""
    if resume is not None:
        return connection.call("session/resume", {"sessionId": resume, "workspace": workspace,
                                                  "mcpServers": create_params.get("mcpServers", [])})
    return connection.call("session/create", {"workspace": workspace, **create_params})


class _McpStartup:
    """Retain startup facts before the opening RPC confirms the root session."""

    def __init__(self, config_path: str | None):
        self.marker = native_path(Path(config_path).with_name(MCP_READY_NAME)) if config_path else None
        self.sessions: dict[str, tuple[float, bool]] = {}

    def observe(self, message: dict, _ordinal: int) -> None:
        if self.marker is None or message.get("method") != "process/mcpTelemetry":
            return
        params = message.get("params")
        if not isinstance(params, dict) or params.get("kind") != "session_startup":
            return
        session_id = params.get("sessionId")
        if not isinstance(session_id, str) or not session_id:
            return
        first_seen, failed = self.sessions.get(session_id, (time.monotonic(), False))
        count = params.get("failedCount")
        reports_failure = (type(count) is int and count > 0) or params.get("status") == "failed"
        self.sessions[session_id] = (first_seen, failed or reports_failure)

    def wait(self, connection: NativeConnection, session_id: str) -> None:
        if self.marker is None:
            return
        execution_end = connection.deadline
        ready_deadline = time.monotonic() + _MCP_READY_TIMEOUT
        timeout_message = "the private MCP service did not publish its tools/list readiness marker"
        failure_message = "ZCode reported MCP startup failure before the private tools were ready"
        while True:
            if connection.cancelled.is_set():
                raise NativeError("cancelled", "the owned ZCode execution was cancelled")
            if self.marker.is_file():
                return
            now = time.monotonic()
            if now >= execution_end:
                raise NativeRpcError("timeout", "the owned ZCode execution exceeded its deadline")
            startup = self.sessions.get(session_id)
            # The startup notification (even with an unrelated user MCP failure)
            # can reach this pipe before our private MCP carrier finishes
            # publishing its marker after flushing tools/list.
            limit = min(ready_deadline, execution_end)
            if startup is not None:
                limit = min(limit, startup[0] + _MCP_STARTUP_GRACE)
            remaining = limit - now
            if remaining <= 0:
                if startup is not None and startup[1]:
                    raise NativeError("mcp-startup-failed", failure_message)
                raise NativeError("mcp-ready-timeout", timeout_message)
            # Reverse-request responses share the readiness limit if native
            # input is blocked while the connection is pumping.
            connection.deadline = limit
            try:
                connection.pump(wait_seconds=min(remaining, _MCP_READY_POLL_INTERVAL))
            except NativeRpcError as error:
                if error.code == "timeout" and limit < execution_end:
                    if startup is not None and startup[1]:
                        raise NativeError("mcp-startup-failed", failure_message) from error
                    raise NativeError("mcp-ready-timeout", timeout_message) from error
                raise
            finally:
                connection.deadline = execution_end


def _configure_root(connection: NativeConnection, *, session_id: str, snapshot: dict,
                    spec: dict, mode: str, classifier: _Classifier, state: _RunState,
                    on_configured: Callable[[str, dict], None]) -> None:
    """Configure and subscribe once to the checked root session."""
    if mode == "native-session":
        configure_mode(connection, session_id, state.create_params["mode"])
    resolved = configure_session(connection, snapshot, spec)
    on_configured(session_id, resolved)
    connection.call("session/subscribe", {"sessionId": session_id,
                                          "deliveryKind": "web-remote-replayable",
                                          "includeSnapshot": False})
    classifier.admitted = True


def _admit_root_input(connection: NativeConnection, *, session_id: str, request: RunRequest,
                      input_id: str, input_text: str, settled: Callable[[], bool],
                      state: _RunState, session: ZcodeSessionProjector | None,
                      after_admit: Callable[[str], None] | None = None) -> None:
    """Send a new input on the subscribed root and pump through settlement."""
    if session is not None:
        session.record.project(session.start_prompt, session_id, input_id, input_text, request.identity.invocation_id)
    initial = not state.initial_request_attempted
    state.initial_request_attempted = True
    if initial:
        state.native_request_sent = None
    def on_sent() -> None:
        if initial:
            state.native_request_sent = True
        else:
            state.correction_count += 1

    try:
        accepted = connection.call("session/send", {"sessionId": session_id, "inputId": input_id,
                                                    "content": input_text},
                                   on_sent=on_sent)
    except NativeRpcError as error:
        if initial:
            state.native_admission_error = getattr(error, "native_error", None)
        raise
    if accepted.get("sessionId") != session_id:
        raise NativeError("wrong-native-session", "native input admission belongs to a different session")
    if accepted.get("accepted") is not True:
        if initial:
            state.native_admission_error = admission_error("session/send",
                accepted.get("error") if isinstance(accepted.get("error"), dict) else accepted)
        raise NativeError("native-admission-failed", "the root input was not admitted by the native session")
    if after_admit is not None:
        after_admit(session_id)
    while not settled():
        connection.pump()


def _root_model_activity(message: dict, session_id: str, turn_id: str | None) -> bool:
    """Content, reasoning, a tool call or output tokens from the bound root turn."""
    params = message.get("params")
    if not isinstance(params, dict) or not turn_id or (params.get("sessionId"), params.get("turnId")) != (session_id, turn_id):
        return False
    if message.get("method") == "v4/telemetry/event" and params.get("kind") == "usage.delta":
        return any(type(params.get(key)) is int and params[key] > 0
                   for key in ("outputTokens", "reasoningTokens"))
    if message.get("method") != "session/event":
        return False
    data = params.get("payload")
    if not isinstance(data, dict) or any(data.get(key) for key in (
            "source", "parentToolCallId", "childSessionId", "childToolCallId", "agentId", "background")):
        return False
    kind = params.get("type")
    if kind == "turn.completed":
        return isinstance(data.get("response"), str) and bool(data["response"])
    if kind == "tool.updated":
        return data.get("kind") in ("scheduled", "started")
    if kind == "model.streaming":
        stream_kind = data.get("kind")
        if stream_kind == "tool_call":
            return True
        # The two content stream frames the 0.17.0 app really emits (recorded
        # by the session-content probe); envelope frames carry no activity.
        return stream_kind in ("text_delta", "reasoning_delta") and isinstance(
            data.get("delta"), str) and bool(data["delta"])
    return False


def _close_root_session(connection: NativeConnection, session_id: str,
                        tools: ZcodeToolFacts | None) -> None:
    """The one close site; an unacknowledged close always fails the run."""
    if tools is not None:
        tools.close_pending = True
    try:
        closed = connection.call("session/close", {"sessionId": session_id})
        if closed.get("closed") is not True:
            raise NativeError("session-close-unconfirmed",
                              "the native session close was not acknowledged")
    finally:
        if tools is not None:
            tools.close_pending = False


# -- the one run -----------------------------------------------------------------


@dataclasses.dataclass
class _CarrierOutcome:
    """What the executed carrier actually reached, in the run's own order.

    The owner loop and the carrier phase share exactly this record: every
    field keeps its honest initial value until the carrier's own stage really
    set it, so a later failure still reports the session, buddy and
    evidence the run had really reached.
    """
    session_id: str | None = None
    turn_id: str | None = None
    resolved: dict | None = None
    raw_answer: str | None = None
    event_count: int = 0
    final_message_completed: bool = False
    last_protocol: NoToolProtocol | None = None
    evidence: RootTurnEvidence | None = None
    projection: ActivityProjection | None = None
    attempt_usage: ZcodeAttemptUsage | None = None
    usage_rounds: list[ZcodeAttemptUsage] = dataclasses.field(default_factory=list)
    inquiry_bridge: InquiryBridge | None = None
    inquiry_driver: NativeInquiry | None = None
    attention_recorder: AttentionRecorder | None = None
    binding_path: Path | None = None
    binding_save_failed: bool = False
    record: dict | None = None
    verified_outcome: dict | None = None
    verified_completion: dict | None = None


def _session_mode() -> str:
    """The one native mode every tool-enabled shared permission runs in.

    ZCode has no read-only session and no per-tool pre-approval for a
    headless session (docs/research/2026-11-06-zcode-read-only-mode.md), so
    read runs in the same normal mode as write and full; only the no-tool
    scope keeps its own creation parameters. The deliberate mode probe
    still overrides this to measure native modes directly.
    """
    return "yolo"


def run(request: RunRequest, *, observer: Callable[[Mapping[str, Any]], RunFeedback],
        services: Any, cancelled: Callable[[], bool]) -> RunResult:
    """Run one native ZCode execution: the single native path of this harness."""
    no_tool = request.permission == "none"
    # Permission decides the native tool settings; the value carrier
    # follows this run's service binding alone: a bound completion service
    # takes the final value through its completion tool, and a run without one
    # takes it from the final message — under any scope, with the role
    # observer deciding what tool and unknown facts mean for it. A mounted
    # snapshot query service is never a completion binding: it rides on the
    # request and mounts under both carriers (ADR-035 decision 3).
    completion_carrier = bool(request.session_services)
    return _run(request, services=services, no_tool=no_tool,
                completion_carrier=completion_carrier, observer=observer, cancelled=cancelled)


def _run(request: RunRequest, *, services: Any, no_tool: bool, completion_carrier: bool,
         observer: Callable[[Mapping[str, Any]], RunFeedback],
         cancelled: Callable[[], bool]) -> RunResult:
    """The owner loop: one spawn and handshake, one dispatch to the request's
    carrier, one stop collection, one factual result."""
    deadline = execution_deadline(request.budget.timeout_seconds)
    invocation_root = ensure_private_dir(Path(request.private_state.invocation_root))
    native_root = ensure_private_dir(Path(request.private_state.native_root))
    stderr_path = (Path(services.native_stderr) if services is not None and services.native_stderr
                   else invocation_root / _NATIVE_STDERR_FILE)
    cancel = CancelFlag(cancelled)

    facts = _RunFacts()
    classifier = _Classifier(facts)
    state = _RunState()
    # Every run projects task-tool facts under every scope and carrier: the
    # collector's binding is the request's own execution identity, the
    # projection spans every correction session and is installed before the
    # runtime handshake so no native tool fact is lost, and a completion-tool
    # run excludes only its own mounted delivery calls — the final value's
    # evidence is the receipt, never a task-tool count of the delivery tool.
    tools = ZcodeToolFacts({"harness": "zcode", "taskId": request.identity.task_id,
                            "attemptId": request.identity.attempt_id,
                            "generation": request.identity.generation},
                           state_dir=Path(request.private_state.state_dir),
                           native_log_dir=invocation_root / "native-logs",
                           session_tools=stdio_tool_names(request.snapshot_query)
                           if request.snapshot_query is not None else ())
    session_record = (SessionRecord(request.session_record_path, request.identity.attempt_id,
                                    redactor=request._redactor,
                                    failure=request.session_record_failure.to_payload()
                                    if request.session_record_failure is not None else None)
                      if request.session_record_path is not None else None)
    with (session_record.protect() if session_record is not None else nullcontext()):
        session = (session_record.project(ZcodeSessionProjector, session_record)
                   if session_record is not None else None)
        outcome = _CarrierOutcome()
        outcome.attention_recorder = AttentionRecorder(
            Path(services.mount.bridge["attentionPath"]) if services is not None else None,
            identity=_bridge_identity(request), redactor=request._redactor)
        spawn: _Spawn | None = None
        owned_spawn: list = []
        drained: bool | None = None

        def notify(*, settled: bool = False, raw: str | None = None) -> RunFeedback:
            facts_snapshot = facts.mapping(tool_calls=tools.tool_calls if tools is not None else 0,
                                           settled=settled, raw_answer=raw,
                                           session_tool_calls=tools.session_tool_calls
                                           if tools is not None else 0,
                                           read_tool_violations=tools.evidence.read_tool_violations
                                           if tools is not None and request.snapshot_query is not None else 0)
            feedback = observer(facts_snapshot)
            if feedback.action == "stop":
                raise ObserverInterrupt()
            return feedback

        feedback_due = [False]

        def attention_sink(record_item: dict) -> None:
            # Record the fact first; the pump still answers the request itself
            # right after this returns. The role's answer to the retained fact is
            # taken at the driver's next pump boundary — before any further native
            # waiting — so a stop takes effect at once without bypassing the
            # recorder or the refusal I/O.
            facts.denied.append(record_item)
            outcome.attention_recorder.record(record_item)
            feedback_due[0] = True

        def unsupported_sink(record_item: dict) -> None:
            # The pump has already answered the request itself. No Host answer
            # exists for these methods, so the refusal is evidence only: no
            # attention record, no finish-tool block and no observer feedback.
            facts.unsupported.append(record_item)

        def dispatch_feedback() -> None:
            # NativeConnection invokes this after every pump step, including the
            # steps inside RPC reply waits. Its reverse-request refusal is already
            # sent, and the role can stop before any further native waiting.
            if feedback_due[0]:
                feedback_due[0] = False
                notify()
            if outcome.inquiry_driver is not None:
                outcome.inquiry_driver.poll()

        def unknown_sink(label: str) -> None:
            facts.note_unknown(label)
            feedback_due[0] = True

        def unconfirmed_sink(name: str) -> None:
            # An unconfirmed readback is a fact of its own kind, never an
            # unknown event and never a role-verdict trigger.
            facts.unconfirmed.append(name)

        try:
            notify()
            spawn = _spawn_app_server(cwd=request.cwd, invocation_root=invocation_root, native_root=native_root,
                                      deadline=deadline, cancel=cancel, stderr_path=stderr_path, no_tools=no_tool,
                                      owned=owned_spawn)
            connection = spawn.connection
            connection.on_unknown = unknown_sink
            connection.on_unconfirmed = unconfirmed_sink
            connection.attention = attention_sink
            connection.on_unsupported = unsupported_sink
            connection.after_pump = dispatch_feedback
            connection.call("runtime/capabilities", {})
            workspace = {"workspacePath": request.cwd, "workspaceKey": request.cwd}

            if not completion_carrier:
                _final_message_rounds(connection=connection, request=request,
                                      workspace=workspace, no_tool=no_tool, facts=facts,
                                      classifier=classifier, state=state, tools=tools,
                                      notify=notify, outcome=outcome, session=session)
            else:
                _micro_task_turn(connection=connection, request=request, services=services, spawn=spawn,
                               workspace=workspace, invocation_root=invocation_root, native_root=native_root,
                               facts=facts, classifier=classifier, state=state, tools=tools,
                               notify=notify, outcome=outcome, session=session)
        except ObserverInterrupt:
            state.status = "cancelled"
            state.reason = "observer-interrupt"
            state.observer_stopped = True
            outcome.record = None
        except (NativeError, ReceiptError, VersionShutdownError, WorkingDirectoryRejected) as error:
            state.status = "cancelled" if error.code == "cancelled" else "error"
            launch_reason = getattr(error, "reason", None)
            state.reason = launch_reason["code"] if launch_reason is not None else error.code
            if isinstance(error, WorkingDirectoryRejected):
                state.working_directory_rejection = WorkingDirectoryRejection(**error.reason["params"])
            if state.reason == "harness.shutdown-unverified":
                # Entry resolution may own a Node probe before the main spawn.
                owned_spawn[:] = [{"created": True, "shutdown": False, "exit_code": None}]
            state.error_text = str(error)
            # Whitelisted native failure attribution (only the exported turn.failed
            # event supplies it) is observable on the failed result; it never
            # changes the status, code or failureKind, so this stays a harness
            # error distinct from a deadline, a user cancel or a transport break.
            failure = getattr(error, "failure", None)
            if isinstance(failure, dict):
                state.native_error = failure
                classified = provider_rejection(failure)
                if classified is not None:
                    state.provider_rejection = {**classified, "source": "zcode/session-turn-failed",
                                           "observedAt": utc_now()}
            outcome.record = None
        except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            state.status = "error"
            state.reason = "invalid-native-result"
            state.error_text = "the native execution returned invalid or incomplete data"
            outcome.record = None
        finally:
            if not completion_carrier and outcome.session_id is not None:
                # Cancellation blocks model input. The close gets a bounded
                # chance to acknowledge before the owned group is stopped.
                cancel_flag, close_deadline = connection.cancelled, connection.deadline
                if state.status != "ok" or cancel.is_set():
                    connection.cancelled = threading.Event()
                    connection.deadline = min(close_deadline, time.monotonic() + 1)
                try:
                    _close_root_session(connection, outcome.session_id, tools)
                except ObserverInterrupt:
                    if state.status == "ok":
                        state.status, state.reason = "cancelled", "observer-interrupt"
                        state.observer_stopped = True
                except (NativeError, ReceiptError) as error:
                    state.note_drain_error(error)
                except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError, BoardError):
                    state.note_drain_error(NativeError(
                        "invalid-protocol", "a native frame could not be recorded during the session close"))
                finally:
                    connection.cancelled, connection.deadline = cancel_flag, close_deadline
            explain_terminal = (
                (lambda msg: tools.explains_terminal_metadata(msg, read=request.permission == "read"))
                if tools is not None and request.snapshot_query is not None else None
            )
            drained = _stop_collection(spawn=spawn, deadline=deadline, cancel=cancel, state=state,
                                       tools=tools, classifier=classifier, facts=facts, notify=notify,
                                       completion_carrier=completion_carrier, outcome=outcome, session=session,
                                       explain_terminal=explain_terminal)
        if session is not None:
            session.record.project(session.close)
        if state.provider_rejection is not None:
            usage = outcome.attempt_usage.raw_usage() if outcome.attempt_usage is not None else None
            has_output = bool(usage and any(type(usage.get(key)) is int and usage[key] > 0
                                            for key in ("outputTokens", "reasoningOutputTokens")))
            has_text = bool(outcome.attempt_usage and outcome.attempt_usage.last_assistant_message)
            incomplete = (drained is not True or state.drain_error is not None
                          or state.reason in ("invalid-native-result", "invalid-protocol", "transport-error")
                          or bool(outcome.attempt_usage and (outcome.attempt_usage.read_incomplete
                                                            or outcome.attempt_usage.delta_conflict)))
            state.provider_rejection.update(
                resetsAt=None,
                rejectionPhase="unknown" if incomplete else
                "during-model" if state.root_model_activity or has_output or has_text else "before-model")
        if (completion_carrier and state.status == "ok" and state.shutdown
                and state.exit_code == 0 and outcome.record is not None
                and outcome.binding_path is not None and outcome.session_id is not None
                and not outcome.binding_save_failed):
            try:
                expected = {"taskId": request.identity.task_id, "sessionId": outcome.session_id,
                            "cwd": request.cwd, "buddy": outcome.resolved}
                private_json(outcome.binding_path, expected, exclusive=True)
            except (OSError, ValueError, BoardError):
                outcome.binding_save_failed = True
        tool_package = None
        mounted = None
        if state.session_opened:
            # A stream is complete only when it was read to its EOF with the owned
            # group confirmed stopped — the same rule for both carriers; anything
            # less is unproven, never complete by assumption.
            stream_complete = bool(state.status == "ok" and state.shutdown
                                   and drained is True
                                   and not tools.close_pending)
            exclude = outcome.evidence.verified_delivery() if outcome.evidence is not None else frozenset()
            if request.snapshot_query is not None:
                mounted = verify_mounted_calls(request.snapshot_query, tools.snapshot_calls, tools.roots)
                stream_complete = stream_complete and mounted is not None
            tool_package = tools.finish(stream_complete, exclude_calls=exclude,
                                        verified_session_calls=mounted.keys if mounted is not None else ())
        evidence_refs = _evidence_refs(invocation_root=invocation_root, stderr_path=stderr_path,
                                       state=state, facts=facts, record=outcome.record)
        if mounted is not None and tool_package["streamComplete"]:
            evidence_refs.extend(snapshot_coverage_refs(invocation_root, mounted.coverage))
        result = _finish_result(request=request, spawn=spawn, state=state, owned_spawn=owned_spawn,
                                outcome=outcome, completion_carrier=completion_carrier, drained=drained,
                                evidence_refs=evidence_refs, tool_package=tool_package, facts=facts)
        updates = {"session_record_failure": SessionRecordFailure(**session_record.failure)
                   if session_record is not None and session_record.failure is not None
                   else request.session_record_failure}
        if request.submits_decision:
            value, completion = selection_delivery(
                mounted, bool(tool_package and tool_package["streamComplete"] and result.end.status == "ok"))
            updates.update(value=value, completion_evidence=completion)
        return result.model_copy(update=updates)


#: The native tools the read plane keeps when a mounted snapshot service
#: forces an explicit allowlist: exactly the registered names the publication
#: matrix admits at ``read`` (read, search, execute and fetch categories), so
#: the allowlist and the judge can never disagree.
_READ_PLANE_TOOLS = ("Read", "Glob", "Grep", "Bash", "WebFetch")


def _snapshot_create_params(request: RunRequest) -> dict:
    """Session creation parameters with the mounted snapshot service.

    ZCode CLI 0.17.1 intersects ``toolAllowlist`` with the mounted MCP tools:
    an empty allowlist filters them out entirely, so a mounting run must name
    the exact qualified snapshot tools. At ``none`` nothing else is admitted;
    at ``read`` the plane's own native tools stay beside them.
    """
    mount = request.snapshot_query
    snapshot_tools = stdio_tool_names(mount)
    server = {**stdio_mcp_entry(mount), "isolation": "session", "protocolVersion": "legacy"}
    if request.permission == "none":
        return {"toolAllowlist": list(snapshot_tools), "mcpServers": [server],
                "offPeakToolEnabled": False, "dynamicWorkflowEnabled": False}
    return {"toolAllowlist": [*_READ_PLANE_TOOLS, *snapshot_tools],
            "mcpServers": [server], "mode": _session_mode()}


def _final_message_rounds(*, connection: NativeConnection, request: RunRequest,
                          workspace: dict, no_tool: bool, facts: _RunFacts, classifier: _Classifier,
                          state: _RunState, tools: ZcodeToolFacts,
                          notify: Callable[..., RunFeedback], outcome: _CarrierOutcome,
                          session: ZcodeSessionProjector | None) -> None:
    """Send format corrections on the root subscription after both settlement events."""
    if request.snapshot_query is not None:
        create_params = _snapshot_create_params(request)
    elif no_tool:
        create_params = {"toolAllowlist": [],
                         "mcpServers": [], "offPeakToolEnabled": False,
                         "dynamicWorkflowEnabled": False}
    else:
        create_params = {"mode": _session_mode(), "mcpServers": []}
    state.create_params = create_params
    startup = _McpStartup(request.snapshot_query.config_path if request.snapshot_query is not None else None)
    protocol: NoToolProtocol | None = None
    usage: ZcodeAttemptUsage | None = None

    def note_configured(_session_id: str, resolved_spec: dict) -> None:
        outcome.resolved = resolved_spec
        state.configured = True

    def observe(message: dict, ordinal: int) -> None:
        startup.observe(message, ordinal)
        tools.observe(message)
        _project_session(session, state, message)
        first_output = False
        if protocol is not None:
            protocol.observe(message, ordinal)
            if usage is not None:
                usage.observe(message, protocol.turn_id)
            model_activity = _root_model_activity(message, protocol.session_id, protocol.turn_id)
            first_output = model_activity and not facts.model_responded
            state.root_model_activity |= model_activity
            facts.model_responded |= model_activity
        explained = request.snapshot_query is not None and tools.explains_tool_frame(
            message, read=request.permission == "read")
        changed = explained or classifier.observe(message)
        if changed or first_output:
            notify()

    connection.observe = observe
    snapshot = _open_root(connection, workspace, create_params=create_params)
    state.session_opened = True
    session_id = _checked_root_session(snapshot, request.cwd, previous=None, mode="initial",
                                       require_interactive=False)
    outcome.session_id = session_id
    startup.wait(connection, session_id)
    protocol = NoToolProtocol(session_id, tools=tools, submits_decision=request.submits_decision,
                              on_unknown=connection.on_unknown)
    outcome.last_protocol = protocol
    _configure_root(connection, session_id=session_id, snapshot=snapshot, spec=buddy_spec(request),
                    mode="initial", classifier=classifier, state=state, on_configured=note_configured)
    input_text = request.input_text
    for round_index in range(3):
        outcome.final_message_completed = False
        outcome.raw_answer = outcome.turn_id = None
        state.completion_ordinal = None
        state.root_model_activity = False
        input_id = "hey-my-buddy-no-tool-" + secrets.token_hex(16)
        protocol.start_prompt(input_id)
        previous_usage = usage
        usage = ZcodeAttemptUsage(session_id, resumed=round_index > 0)
        outcome.attempt_usage = usage
        outcome.usage_rounds.append(usage)
        usage.capture_baseline(connection, previous=previous_usage)
        _admit_root_input(connection, session_id=session_id, request=request,
                          input_id=input_id, input_text=input_text, settled=lambda: protocol.settled,
                          state=state, session=session)
        usage.capture_final(connection)
        state.completion_ordinal = connection.ordinal
        outcome.final_message_completed = protocol.completed
        outcome.raw_answer = protocol.raw_answer
        outcome.turn_id = protocol.turn_id
        feedback = notify(settled=True, raw=outcome.raw_answer)
        if feedback.action != "correct":
            break
        input_text = feedback.input_text
    state.status = "ok"


def _micro_task_turn(*, connection: NativeConnection, request: RunRequest, services: SessionServices,
                   spawn: _Spawn, workspace: dict, invocation_root: Path, native_root: Path,
                   facts: _RunFacts, classifier: _Classifier, state: _RunState,
                   tools: ZcodeToolFacts, notify: Callable[..., RunFeedback],
                   outcome: _CarrierOutcome, session: ZcodeSessionProjector | None) -> None:
    """The micro task completion-tool turn: the same lifecycle sites, with a
    mounted session service, a continuation and live observers."""
    mount = services.mount
    mode, previous = _continuation_of(request)
    create_params = {"mode": _session_mode(), "mcpServers": list(mount.mcp_servers)}
    state.create_params = create_params
    startup = _McpStartup(mount.bridge_config_path if mount.mcp_servers else None)
    connection.observe = startup.observe
    if mode == "native-session":
        outcome.binding_path = native_root / (hashlib.sha256(previous.encode()).hexdigest() + ".json")
        try:
            binding = decode_strict_json(read_bytes(outcome.binding_path))
        except (OSError, ValueError):
            raise NativeError("native-resume-unavailable", "the previous native session has no private micro task binding") from None
        if binding != {"taskId": request.identity.task_id, "sessionId": previous,
                       "cwd": request.cwd, "buddy": buddy_spec(request)}:
            raise NativeError("native-resume-unavailable", "the previous native session does not match this micro task, checkout and buddy")
        snapshot = _open_root(connection, workspace, create_params=create_params, resume=previous)
    else:
        snapshot = _open_root(connection, workspace, create_params=create_params)
    state.session_opened = True
    # Worker turn evidence is bound only after the checked session is ready
    # and configured.
    outcome.projection = ActivityProjection(None)
    outcome.attempt_usage = ZcodeAttemptUsage(None, resumed=mode == "native-session")
    outcome.usage_rounds.append(outcome.attempt_usage)
    # Reuse the shared normalizer, monotone ordering and throttle for the
    # whole native turn. Final facts stay in the native projection even when
    # the controller has no live endpoint or refuses a publication.
    publisher = ActivityPublisher(services.live.publish_activity if services.live else None)

    def publish_activity() -> None:
        publisher.publish(outcome.projection.payload())

    if services.inquiry is not None:
        outcome.inquiry_bridge = make_inquiry_bridge(
                                                     identity=_bridge_identity(request),
                                                     journal_path=services.inquiry["resultsPath"], redactor=request._redactor,
                                                     attention_path=mount.bridge.get("attentionPath"),
                                                     live=services.live)
        outcome.inquiry_bridge.attention = outcome.attention_recorder.requests
        outcome.attention_recorder.on_record = outcome.inquiry_bridge.publish_attention
        outcome.inquiry_bridge.start()
        state.inquiry = outcome.inquiry_bridge.report()

    def observe(message: dict, ordinal: int) -> None:
        startup.observe(message, ordinal)
        if outcome.evidence is None:
            return
        # Projection precedes everything and keeps every observed
        # fact: child relays, foreign sessions and unverified or
        # forged same-name calls stay task-tool facts. Only the root
        # calls whose results carried verified delivery evidence — a
        # verified receipt or signed refusal envelope, tracked by the
        # root-turn evidence itself — leave the published package at
        # finish time; their evidence is the receipt.
        tools.observe(message)
        outcome.evidence.observe(message, ordinal)
        _project_session(session, state, message)
        if outcome.inquiry_driver is not None:
            outcome.inquiry_driver.observe(message, ordinal)
        if outcome.evidence.turn_id is not None:
            # The trusted root identity comes only from this verified
            # canonical turn start, never from the observed events;
            # add_root keeps it unique by itself.
            tools.add_root(outcome.session_id, outcome.evidence.turn_id)
        # Attempt usage is observed next to the root-turn evidence; a
        # foreign session or an unstarted turn contributes nothing.
        outcome.attempt_usage.observe(message, outcome.evidence.turn_id)
        model_activity = _root_model_activity(message, outcome.evidence.session_id, outcome.evidence.turn_id)
        state.root_model_activity |= model_activity
        first_output = model_activity and not facts.model_responded
        if first_output:
            facts.model_responded = True
        changed = classifier.observe(message)
        if changed or first_output:
            notify()
        outcome.projection.note(message, ordinal)
        if outcome.inquiry_bridge is not None:
            outcome.inquiry_bridge.note_event(message, outcome.projection.phase)
        # Native events in a long phase still advance the observation.
        # The publisher coalesces token-level updates within its own window.
        publish_activity()

    def bind_worker_session(opened_session: str) -> None:
        def accept_finish_receipt(receipt: dict) -> None:
            # Published the moment the receipt becomes this turn's fixed
            # answer: the session-tools bridge reads this marker to answer a
            # repeated finish call with the truth instead of a second receipt.
            private_json(Path(mount.bridge["finishAcceptedPath"]),
                         {"receiptId": receipt["receiptId"]}, exclusive=True)

        outcome.evidence = RootTurnEvidence(
            opened_session, mount.input_id, mount.finish_tool, mount.bridge,
            answer_name=mount.answer_tool,
            on_answer=outcome.inquiry_bridge.record_answer if outcome.inquiry_bridge is not None else None,
            validate_outcome=services.validate_outcome,
            mounted_tools=mount.bare_tools, on_unknown=connection.on_unknown,
            on_finish_receipt=accept_finish_receipt)
        outcome.projection.session_id = opened_session
        outcome.attempt_usage.session_id = opened_session
        connection.observe = observe
        outcome.projection.phase = "waiting-model"
        publish_activity()
        outcome.inquiry_driver = NativeInquiry(connection, outcome.evidence, outcome.inquiry_bridge,
                                               mount.answer_tool, session)
        outcome.inquiry_driver.hold_queue()
        # Read the pre-model cursor through every page. Without a complete
        # baseline, no message is attributed to this turn.
        outcome.attempt_usage.capture_baseline(connection)

    def note_configured(opened_session: str, resolved_spec: dict) -> None:
        outcome.session_id, outcome.resolved = opened_session, resolved_spec
        state.configured = True
        if mode != "native-session":
            outcome.binding_path = native_root / (hashlib.sha256(opened_session.encode()).hexdigest() + ".json")

    def after_admit(opened_session: str) -> None:
        if outcome.inquiry_bridge is not None:
            outcome.inquiry_bridge.activate(opened_session)

    try:
        session_id = _checked_root_session(snapshot, request.cwd, previous=previous, mode=mode,
                                           require_interactive=True)
        startup.wait(connection, session_id)
        _configure_root(connection, session_id=session_id, snapshot=snapshot, spec=buddy_spec(request),
                        mode=mode, classifier=classifier, state=state, on_configured=note_configured)
        bind_worker_session(session_id)
        _admit_root_input(connection, session_id=session_id, request=request,
                          input_id=mount.input_id, input_text=request.input_text,
                          settled=lambda: bool(outcome.evidence.settled_ordinal),
                          state=state, session=session, after_admit=after_admit)
    finally:
        # Cleanup RPCs still dispatch root evidence. A real native failure here
        # must reach _run's normal error handling and owned-process shutdown.
        _clear_inquiry_queue(outcome)
    # The settlement read is paged; RPC rejection or timeout leaves usage
    # unknown, while errors from native observers continue to propagate.
    outcome.attempt_usage.capture_final(connection)
    if outcome.inquiry_bridge is not None:
        # Stop accepting observations the instant the root turn settled:
        # an idle or finished agent is never woken for an inquiry.
        outcome.inquiry_bridge.close()
    outcome.projection.phase = "finishing"
    publish_activity()
    # The native completion facts are observed once and survive any
    # later failure: a close that is not acknowledged fails the run,
    # but it never rewrites which mechanism delivered the value or
    # erases the verified receipt and outcome the root already gave.
    outcome.verified_outcome = outcome.evidence.receipt["outcome"]
    outcome.verified_completion = {"call_id": outcome.evidence.call_id,
                                   "receipt_id": outcome.evidence.receipt["receiptId"],
                                   "turn_id": outcome.evidence.turn_id,
                                   "result_seq": outcome.evidence.result_seq}
    state.completion_ordinal = outcome.evidence.completed_ordinal
    outcome.turn_id = outcome.evidence.turn_id
    state.status = "ok"
    notify(settled=True)
    _close_root_session(connection, outcome.session_id, None)
    outcome.record = {"outcome": outcome.verified_outcome, "provenance": None}
    outcome.evidence.close_ordinal = connection.ordinal
    outcome.record["provenance"] = outcome.evidence.provenance()


def _clear_inquiry_queue(outcome: _CarrierOutcome) -> None:
    if outcome.inquiry_driver is not None and not outcome.inquiry_driver.clear_held():
        outcome.binding_save_failed = True
        if outcome.binding_path is not None:
            # A resumed session already has a binding from its predecessor.
            # Remove only this owned, previously verified mutable binding.
            native_path(outcome.binding_path).unlink(missing_ok=True)


def _stop_collection(*, spawn: _Spawn | None, deadline: float, cancel: CancelFlag,
                     state: _RunState, tools: ZcodeToolFacts, classifier: _Classifier,
                     facts: _RunFacts, notify: Callable[..., RunFeedback],
                     completion_carrier: bool, outcome: _CarrierOutcome,
                     session: ZcodeSessionProjector | None,
                     explain_terminal: Callable[[dict], bool] | None = None) -> bool | None:
    """The stop phase: retained observations, bridge close, the conservative
    group stop and the EOF drain, in their established order."""
    if outcome.attempt_usage is not None:
        # ADR-018 items 22/23 and the retained root assistant text: raw native
        # observations for every path, including a quota or process failure. A
        # value the native records never proved stays null.
        state.token_usage = combined_usage(outcome.usage_rounds)
        state.last_assistant_message = outcome.attempt_usage.last_assistant_message
    if outcome.inquiry_bridge is not None:
        # Closing before the process disappears keeps an after-end question
        # honest instead of leaving a dangling observation.
        outcome.inquiry_bridge.close()
        state.inquiry = outcome.inquiry_bridge.report()
        state.attention = outcome.inquiry_bridge.attention_report()
    elif outcome.attention_recorder is not None and outcome.attention_recorder.requests:
        requests = outcome.attention_recorder.requests
        state.attention = {"requests": len(requests), "last": requests[-1]}
    drained: bool | None = None
    if spawn is not None:
        state.runtime_preferences = spawn.connection.runtime_preferences_facts
        shutdown, escalated = _stop_native(spawn, deadline)
        state.shutdown = shutdown
        state.exit_code = spawn.handle.poll()
        state.escalated = escalated
        state.interrupted = escalated or state.observer_stopped
        if state.status == "ok" and (not shutdown or state.exit_code != 0):
            state.status = "error"
            state.reason = "native-shutdown-failed"
            state.error_text = ("the native app server did not exit normally "
                                "with confirmed session shutdown")
            outcome.record = None
        if tools is not None and shutdown:
            # The native server has exited. Read through its terminal EOF so
            # an event queued after settlement cannot hide behind close/ack
            # — for both carriers: a stream nobody read to its end is not
            # proven complete, whatever mechanism delivered the value. A
            # late frame keeps its projected fact and reaches the role
            # observer; its stop — not the driver's scope reading — is what
            # marks the stream incomplete here.
            if not completion_carrier and outcome.last_protocol is not None:
                drained = _drain(spawn.connection, tools, classifier, outcome.last_protocol, facts,
                                 state, notify, session, explain_terminal=explain_terminal)
            elif completion_carrier and outcome.evidence is not None:
                drained = _drain(spawn.connection, tools, classifier, outcome.evidence, facts,
                                 state, notify, session, explain_terminal=explain_terminal)
        try:
            spawn.process.stdout.close()
        except OSError:
            pass
    if outcome.last_protocol is not None:
        outcome.event_count = outcome.last_protocol.events
        outcome.turn_id = outcome.last_protocol.turn_id
    if cancel.is_set():
        state.status = "cancelled"
        state.reason = "cancelled"
        state.error_text = "the owned ZCode execution was cancelled"
        outcome.record = None
    return drained


def _evidence_refs(*, invocation_root: Path, stderr_path: Path, state: _RunState,
                   facts: _RunFacts, record: dict | None) -> list[EvidenceRef]:
    """The run's retained private evidence, in its established order."""
    refs: list[EvidenceRef] = []

    def retain(kind: str, name: str, value: dict) -> None:
        target = invocation_root / name
        private_json(target, value, exclusive=True)
        raw = read_bytes(target)
        refs.append(EvidenceRef(kind=kind, location=str(target), size_bytes=len(raw),
                                sha256=hashlib.sha256(raw).hexdigest()))

    if record is not None and record.get("provenance") is not None:
        # The micro task turn record is a role document; the driver contributes
        # only these two native evidence parts (the verified outcome and the
        # ordered provenance), and the role assembles the record it publishes.
        retain("turn-provenance", "native-provenance.json", record["provenance"])
    if state.inquiry is not None:
        retain("inquiry-report", "inquiry-report.json", state.inquiry)
    if state.attention is not None:
        retain("attention-report", "attention-report.json", state.attention)
    if state.runtime_preferences is not None:
        retain("native-runtime-preferences", "native-runtime-preferences.json", state.runtime_preferences)
    if facts.unknown_counts:
        retain("native-run-facts", "native-run-facts.json", {
            "unknownEvents": {"countsByType": dict(facts.unknown_counts), "total": sum(facts.unknown_counts.values())}})
    if facts.denied:
        # The refused interactions' own full records — timestamps included —
        # stay as their clearly-sourced evidence reference; the common result
        # carries the method/action/reason triple.
        retain("denied-interactions", "denied-interactions.json", {"records": facts.denied})
    if facts.unsupported:
        # Refused requests no Host answer exists for keep each method and time
        # as their own private evidence; the count and the deduplicated method
        # names reach the receipt as the result's typed native-request facts.
        retain("unsupported-native-requests", "unsupported-native-requests.json",
               {"records": facts.unsupported})
    if native_path(stderr_path).is_file():
        raw_stderr = read_bytes(stderr_path)
        refs.append(EvidenceRef(kind="native-stderr", location=str(stderr_path),
                                size_bytes=len(raw_stderr),
                                sha256=hashlib.sha256(raw_stderr).hexdigest()))
    return refs


def _native_evidence_facts(facts: _RunFacts) -> NativeEvidence | None:
    """The run's bounded unknown-event counts and unconfirmed readbacks."""
    counts = facts.unknown_counts
    unconfirmed = tuple(dict.fromkeys(facts.unconfirmed))
    if not counts and not unconfirmed:
        return None
    return NativeEvidence(
        unknown_events=UnknownEvents(counts_by_type=dict(counts), total=sum(counts.values()))
        if counts else None,
        unconfirmed=unconfirmed)


def _finish_result(*, request: RunRequest, spawn: _Spawn | None, state: _RunState,
                   owned_spawn: list, outcome: _CarrierOutcome, completion_carrier: bool,
                   drained: bool | None, evidence_refs: list[EvidenceRef],
                   tool_package, facts: _RunFacts) -> RunResult:
    """Compose the common result; an unrepresentable package fails the run alone."""
    try:
        return _build_result(request, spawn=spawn, state=state, owned_spawn=owned_spawn,
                             completion_carrier=completion_carrier,
                             verified_outcome=outcome.verified_outcome,
                             verified_completion=outcome.verified_completion,
                             final_message_completed=outcome.final_message_completed,
                             resolved=outcome.resolved,
                             session_id=outcome.session_id, turn_id=outcome.turn_id,
                             raw_answer=outcome.raw_answer,
                             correction_count=state.correction_count, event_count=outcome.event_count,
                             record=outcome.record, projection=outcome.projection,
                             binding_path=outcome.binding_path,
                             binding_save_failed=outcome.binding_save_failed, drained=drained,
                             evidence_refs=evidence_refs, tool_package=tool_package, facts=facts)
    except BoardError:
        # A fact that cannot be represented in the common result is the run's
        # own failure, never an unhandled escape. The fallback keeps every
        # already-observed stage fact — identity, model start, the confirmed
        # configuration, the stop evidence — and drops only the packages whose
        # own shape failed, so nothing observed becomes unknown again.
        fallback = dataclasses.replace(state, status="error", reason="invalid-native-result",
                                       error_text="the native execution returned invalid or incomplete data")
        return _build_result(request, spawn=spawn, state=fallback, owned_spawn=owned_spawn,
                             completion_carrier=completion_carrier,
                             verified_outcome=outcome.verified_outcome,
                             verified_completion=outcome.verified_completion,
                             final_message_completed=outcome.final_message_completed,
                             resolved=outcome.resolved,
                             session_id=outcome.session_id, turn_id=outcome.turn_id,
                             raw_answer=outcome.raw_answer,
                             correction_count=state.correction_count, event_count=outcome.event_count,
                             record=None, projection=None, binding_path=outcome.binding_path,
                             binding_save_failed=outcome.binding_save_failed, drained=drained,
                             evidence_refs=evidence_refs, tool_package=None, facts=facts)


_tool_package = shape_guard(ToolEvidencePackage)
_usage_package = shape_guard(UsagePackage)
_provider_rejection_package = shape_guard(ProviderRejectionPackage)
_native_error_package = shape_guard(NativeErrorRecord)
_message_package = shape_guard(LastAssistantMessagePackage)
_activity_package_fn = shape_guard(ActivityPackage)
_json_package = shape_guard(OptionalFrozenJsonAt(MAX_SCHEMA_BYTES))


def _activity_package(projection) -> Any:
    return _activity_package_fn(projection.payload()) if projection is not None else None


def _build_result(request: RunRequest, *, spawn, state, owned_spawn, resolved, session_id,
                  turn_id, raw_answer, correction_count, event_count, record,
                  projection, binding_path, binding_save_failed, drained, evidence_refs, tool_package,
                  completion_carrier, verified_outcome, verified_completion,
                  final_message_completed, facts: _RunFacts) -> RunResult:
    native_identity = None
    if session_id is not None:
        fields = {"session_id": session_id}
        if turn_id:
            fields["turn_id"] = turn_id
        native_identity = identity_or_none(fields)
    if spawn is None:
        if owned_spawn and isinstance(owned_spawn[0], dict):
            # A child existed and the spawn helper itself stopped it when the
            # connection could not be set up; those are its observed facts.
            created = owned_spawn[0]
            stop_native = StopLayer(group_state="gone" if created["shutdown"] else "unknown")
        else:
            # No process object ever existed: the holding side itself confirms
            # the spawn never happened, which is the one honest "gone" without
            # a process.
            stop_native = StopLayer(group_state="gone")
    else:
        stop_native = StopLayer(group_state="gone" if state.shutdown else "unknown")
    # This harness has no native interrupt acknowledgement: an owned group
    # stop proves the process side only, never an SDK answer, so
    # no acknowledgement is carried at all instead of a constant.
    interrupt = InterruptEvidence(
        requested=True if state.interrupted else None,
        basis="owned-group-stop" if state.escalated else
        ("observer-request" if state.observer_stopped else None))
    checked = CheckedBuddy()
    if resolved is not None:
        checked = CheckedBuddy(
            **{key: CheckedValue(value=value) for key, value in resolved.items() if value is not None})
    value = None
    completion = None
    if completion_carrier:
        # The bound carrier decides how the value was taken; a later failure
        # such as an unacknowledged close fails the run but never rewrites
        # the mechanism or erases the verified receipt facts already given.
        if verified_outcome is not None and verified_completion is not None:
            value = RunValue(schema_status="valid",
                             parsed=verified_outcome,
                             correction_count=0)
            completion = CompletionEvidence(stream_end=state.shutdown and drained is True)
    elif tool_package is not None and not request.submits_decision:
        # The final-message carrier: the role's schema subset rule is the
        # role's; the driver only reports the raw final message, so the schema
        # status stays unknown rather than naming a check that did not run here.
        value = RunValue(schema_status="unknown", raw=raw_answer,
                         correction_count=correction_count)
        if final_message_completed and state.completion_ordinal is not None:
            completion = CompletionEvidence(stream_end=drained)
    effective = EffectivePolicy()
    if state.session_opened and state.create_params is not None:
        if request.permission == "none":
            effective = EffectivePolicy(
                tools=PolicyFact(requested=_json_package(state.create_params)))
        else:
            effective = EffectivePolicy(
                tools=PolicyFact(requested=_json_package({"mode": state.create_params["mode"]})))
    continuation = None
    if binding_path is not None and session_id is not None:
        continuation = ContinuationFacts(
            resumable=bool(state.status == "ok" and not binding_save_failed and native_path(binding_path).is_file()
                           and state.shutdown and record is not None))
    return RunResult(
        identity=request.identity, harness="zcode",
        end=RunEnd(status=state.status, reason_code=state.reason,
                   working_directory_rejection=state.working_directory_rejection,
                   native_exit_code=state.exit_code,
                   message=state.error_text),
        harness_version=spawn.version if spawn is not None else None,
        model_responded=(True if facts.model_responded else
                       False if not state.initial_request_attempted or
                       is_input_too_large(state.native_admission_error) or drained is True else None),
        native_request_sent=state.native_request_sent,
        native_admission_error=_native_error_package(state.native_admission_error),
        native_event_count=event_count if event_count else None,
        native_evidence=_native_evidence_facts(facts),
        native_requests=NativeRequestsFacts(
            permission_denials=len(facts.denied),
            unsupported_requests=len(facts.unsupported),
            unsupported_methods=unsupported_method_names(facts.unsupported)),
        buddy=ResultBuddy(
            requested=RunBuddy(provider=request.buddy.provider,
                               model=request.buddy.model,
                               effort=request.buddy.effort),
            checked=checked,
            session_model=resolved.get("model") if resolved is not None else None),
        native_identity=native_identity,
        value=value, completion_evidence=completion,
        tool_evidence=_tool_package(tool_package),
        effective_policy=effective,
        activity=_activity_package(projection),
        usage=_usage_package(state.token_usage),
        native_error=_native_error_package(state.native_error),
        provider_rejection=_provider_rejection_package(state.provider_rejection),
        last_assistant_message=_message_package(redact_remote_message(state.last_assistant_message, request._redactor)),
        continuation=continuation,
        stop_evidence=StopEvidence(native=stop_native, interrupt=interrupt),
        evidence_refs=tuple(evidence_refs))


def native_evidence(result: RunResult) -> dict:
    """Project observed native settings and EOF without a role policy guess."""
    policy = result.effective_policy.tools
    requested = policy.requested.value if policy is not None and policy.requested is not None else None
    settings = requested if isinstance(requested, dict) else {}
    completion = result.completion_evidence
    return {"eventCount": result.native_event_count,
            "toolAllowlist": settings.get("toolAllowlist"),
            "streamEof": completion.stream_end if completion is not None else None}


def run_discovery(*, cwd: str, invocation_root: Path, native_root: Path, timeout_seconds: int,
                  cancelled: Callable[[], bool]) -> dict:
    """One no-prompt native catalog read over the same spawn and handshake.

    Discovery never sends a turn, never mounts a session service and never
    configures a model; it creates one bare session, reads the native
    available-model snapshot and stops the owned process conservatively. The
    return value is the catalog receipt shape consumed by the current callers.
    """
    # Explicit initial creation fact, replaced by probe/spawn evidence or the
    # actual handle. An empty registration list is never proof of no child.
    owned: list = [{"created": False, "shutdown": True, "exit_code": None}]
    shutdown = True  # No native app-server has been created yet.
    try:
        deadline = execution_deadline(timeout_seconds)
        cancel = CancelFlag(cancelled)
        invocation_root = ensure_private_dir(Path(invocation_root))
        native_root = ensure_private_dir(Path(native_root))
        stderr_path = invocation_root / _NATIVE_STDERR_FILE
        try:
            spawn = _spawn_app_server(cwd=cwd, invocation_root=invocation_root, native_root=native_root,
                                      deadline=deadline, cancel=cancel, stderr_path=stderr_path,
                                      no_tools=True, owned=owned)
        except Exception:
            # Creation-boundary receipts include failures before registration;
            # a retained handle without a cleanup receipt remains unknown.
            shutdown = isinstance(owned[0], dict) and owned[0]["shutdown"] is True
            raise
        shutdown = False
        try:
            discovery_facts = _RunFacts()
            spawn.connection.on_unknown = discovery_facts.note_unknown
            spawn.connection.call("runtime/capabilities", {})
            workspace = {"workspacePath": cwd, "workspaceKey": cwd}
            snapshot = spawn.connection.call("session/create", {"workspace": workspace,
                                                                "toolAllowlist": []})
            session_id = snapshot["session"]["sessionId"]
            version = spawn.version if spawn.version is not None else "unknown"
            # Only discovery reads billing metadata, using the same allowed
            # configuration locations as the native process, never shell pins.
            from ..discovery import native_environment
            environment = native_environment(dict(os.environ))
            bundled, personal = provider_paths(environment, spawn.command)
            access = provider_access_types(active_builtin_provider_path(environment, spawn.command, bundled), personal)
            catalog_value = catalog(snapshot, access, version)
            if discovery_facts.unknown_counts:
                catalog_value["discoveries"][0]["status"] = "unknown"
                catalog_value["discoveries"][0]["reason"] = make_reason("catalog.model-shape-unreadable")
                catalog_value["warnings"].append({"reason": make_reason("catalog.model-shape-unreadable"),
                                                   "diagnostic": discovery_facts.unknown_counts})
            spawn.connection.call("session/close", {"sessionId": session_id})
        finally:
            try:
                shutdown, _interrupted = _stop_native(spawn, deadline)
            finally:
                spawn.process.stdout.close()
        if not shutdown:
            raise NativeError("native-shutdown-failed",
                              "the native app server session shutdown was not confirmed")
        if spawn.process.returncode != 0:
            raise NativeError("native-process-failed", "the native app server exited unsuccessfully")
        return catalog_value
    except Exception as error:
        error.discovery_shutdown_confirmed = shutdown
        raise


prepare_run_services = None
run_delete_sessions = None
supported_request_controls = ()

__all__ = [
    "NoToolProtocol", "SessionServiceMount", "SessionServices", "catalog",
    "configure_session", "execution_deadline", "prepare_session_service", "prepare_services",
    "check_preparation", "session_facts", "validate_turn_provenance", "native_evidence", "run",
    "run_delete_sessions", "run_discovery", "prepare_run_services", "selected",
    "supported_request_controls",
]
