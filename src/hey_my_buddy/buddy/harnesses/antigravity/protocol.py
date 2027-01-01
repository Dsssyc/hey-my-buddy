"""Antigravity ACP native-shape projection: the start guard, tool facts and the root turn.

The installed ``agy acp`` agent (Antigravity CLI 1.5.22, CLI form) speaks ACP v1 over stdio with
its own extensions, recorded in the Track 0 probes note of 2026-12-02 and in the raw frames
observed on 2026-12-03: a mounted stdio MCP tool is presented as ``mcp_<server>_<tool>``; a tool
frame carries the canonical tool name in ``name`` and a human summary in ``title`` (for
``run_command`` the command line itself), and its raw input names a file target as the
PascalCase ``Path``; a turn opens with a ``usage_update`` whose ``used`` is
``0`` and with ``session_info_update`` before the model runs; ``session_info_update`` and
``config_option_update`` describe the session's bookkeeping. This module projects those shapes
into the shared vocabularies and verifies what the role's session tools returned. Classification
only: a native tool name goes through the fixed shared table and an unknown name stays ``other``.
Whether an observed fact is allowed is judged by the blackboard, never here.
"""
from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from pathlib import Path

from ....json_codec import canonical_json
from ....timestamps import utc_now as _now
from ....protocol.activity import (
    MAX_EVENT_SEQ,
    native_tool_name,
)
from ....protocol.tool_evidence import ToolEventEvidence, normalize_tool_event
from ..acp.client import PermissionPolicy
from ..session_receipts import refusal_shaped, verify_inquiry_receipt, verify_receipt, verify_tool_refusal
from ..snapshot_mount import ObservedSnapshotCalls

HARNESS = "antigravity"
#: ``agy acp`` presents a mounted stdio MCP tool as ``mcp_<server>_<tool>`` (ADR-037 decision 7).
MCP_SEPARATOR = "_"

#: The ``session/update`` kinds the installed agent sends: the public ACP kinds beside its own
#: ``session_info_update`` and ``config_option_update``. Any other kind is legal-shaped but
#: unclassified: it is retained as an unknown-event fact for the role observer, never dropped
#: and never guessed.
UPDATE_KINDS = frozenset({
    "user_message_chunk", "agent_message_chunk", "agent_thought_chunk", "tool_call",
    "tool_call_update", "plan", "available_commands_update", "current_mode_update", "usage_update",
    "session_info_update", "config_option_update",
})
_TERMINAL_STATUS = frozenset({"completed", "failed"})
#: Only the most recent terminal call identities per session tool are kept; a much later
#: duplicate terminal result for an evicted identity is ignored.
MAX_RETAINED_INQUIRY_CALLS = 64


class NativeError(Exception):
    """One driver-owned protocol failure; ``code`` is the run's reason code."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


# -- the model-start guard ------------------------------------------------------------


def model_responded(update: dict) -> bool:
    """Whether one ``session/update`` proves the model produced something in this turn.

    Antigravity CLI 1.5.22 opens every turn with ``usage_update`` (``used: 0``) and
    ``session_info_update`` before the model runs, so neither is a start: a non-positive
    ``used`` and the session's bookkeeping kinds (``session_info_update``,
    ``config_option_update``, ``available_commands_update``, ``current_mode_update``) never
    count. Only a content chunk, a tool event, a plan or a positive usage count does.
    """
    kind = update.get("sessionUpdate")
    if kind in ("tool_call", "tool_call_update"):
        return isinstance(update.get("toolCallId"), str) and bool(update["toolCallId"])
    if kind in ("agent_message_chunk", "agent_thought_chunk"):
        content = update.get("content")
        return isinstance(content, dict) and any(
            isinstance(content.get(key), str) and bool(content[key])
            for key in ("text", "content"))
    if kind == "plan":
        return isinstance(update.get("entries"), list)
    if kind == "usage_update":
        return any(type(update.get(key)) is int and update[key] > 0
                   for key in ("used", "outputTokens", "reasoningTokens"))
    return False


# -- the tool-fact projection ---------------------------------------------------------


def _bounded_text(value: object) -> str | None:
    return value if isinstance(value, str) and 0 < len(value) <= 512 else None


def _status_outcome(status: str) -> str:
    return "success" if status == "completed" else "failure"


def resolve_mcp_tool(name: str | None, raw_input: object,
                     mcp_routes: Mapping[tuple[str, str], str]) -> tuple[str | None, object]:
    """Unwrap Antigravity CLI 1.6.2+ ``call_mcp_tool`` frames for mounted servers only.

    Direct ``mcp_<server>_<tool>`` frames (Antigravity CLI 1.5.22) pass through unchanged.
    A ``call_mcp_tool`` wrapper resolves to the mounted qualified tool name and its
    ``Arguments`` payload only when ``(ServerName, ToolName)`` matches an exact mounted
    server/tool pair; any other ``call_mcp_tool`` keeps its raw name so permission
    policies and tool-evidence checks still refuse foreign MCP servers.
    """
    if name == "call_mcp_tool" and isinstance(raw_input, dict):
        server = _bounded_text(raw_input.get("ServerName"))
        tool = _bounded_text(raw_input.get("ToolName"))
        if server and tool:
            mapped = mcp_routes.get((server, tool))
            if mapped is not None:
                return mapped, raw_input.get("Arguments")
    return name, raw_input


class AntigravityToolFacts:
    """One run's tool-fact projection across its prompts on the same session.

    The same collector spans the root prompt, every steered prompt and every correction of
    the attempt, so identities and call counts accumulate over the attempt's shared deadline.
    The agent names each call exactly in ``name`` — ``read_file``, ``run_command``,
    ``mcp_<server>_<tool>`` — so the fixed shared table on that name alone decides the
    category, and an unrecognized name, an MCP tool and a brand-new tool row all stay
    ``other`` while still being retained as facts. The human ``title`` beside it (``File
    a.txt``, the command line of a ``run_command``) is display text and is never read here. Trusted root identities enter only
    through :meth:`add_root`, which the driver calls from its own session receipts.
    """

    def __init__(self, binding: dict, *, state_dir: Path, session_tools=(),
                 mcp_routes: Mapping[tuple[str, str], str] = ()):
        self.evidence = ToolEventEvidence(binding, state_dir=state_dir,
                                          session_service_tools=session_tools)
        self.roots: list[dict] = []
        self.close_pending = False
        #: The mounted snapshot service's qualified tool names, with the observed native
        #: calls the driver later verifies against the ledger.
        self.session_tools = frozenset(session_tools)
        self._mcp_routes: dict[tuple[str, str], str] = dict(mcp_routes)
        self.snapshot_calls = ObservedSnapshotCalls(names=self.session_tools)
        self._session_starts: set[tuple[str, str]] = set()
        self._names: dict[tuple[str, str], str] = {}

    def add_root(self, session_id: object) -> None:
        """Record one trusted root identity from the driver's own session receipt."""
        session = _bounded_text(session_id)
        identity = {"sessionId": session} if session else {}
        if identity and identity not in self.roots:
            self.roots.append(identity)

    def close_root(self, session_id: object) -> None:
        """Record an actual native turn end before transport drain finishes."""
        session = _bounded_text(session_id)
        if session:
            self.evidence.close_root({"sessionId": session})

    def observe(self, message: dict) -> None:
        """Project the tool facts of one raw notification, judging nothing."""
        if not isinstance(message, dict):
            return
        params = message.get("params")
        if message.get("method") != "session/update" or not isinstance(params, dict):
            return
        update = params.get("update")
        if not isinstance(update, dict):
            return
        kind = update.get("sessionUpdate")
        if kind not in ("tool_call", "tool_call_update"):
            return
        identity = {}
        session = _bounded_text(params.get("sessionId"))
        if session:
            identity = {"sessionId": session}
        call_id = _bounded_text(update.get("toolCallId"))
        name = _bounded_text(update.get("name"))
        if kind == "tool_call":
            resolved_name, resolved_args = resolve_mcp_tool(name, update.get("rawInput"), self._mcp_routes)
            self._project(identity, call_id, resolved_name, "start", "unknown")
            self._observe_snapshot_start(identity, call_id, resolved_name, resolved_args)
            if isinstance(update.get("status"), str) and update["status"] in _TERMINAL_STATUS:
                # A one-frame call: the opening frame already carries the terminal
                # status, so the same named call gets its end fact from it.
                self._project(identity, call_id, resolved_name, "end", _status_outcome(update["status"]))
                self._observe_snapshot_end(identity, call_id, resolved_name, update)
            return
        if update.get("status") not in _TERMINAL_STATUS:
            return  # pending/in_progress: no settled fact exists yet
        # The call's name is the one its opening frame announced; an end frame that
        # arrives without one (a replayed history) names the call itself.
        remembered = self._names.get((session, call_id)) if session and call_id else None
        if remembered is None:
            remembered, _ = resolve_mcp_tool(name, update.get("rawInput"), self._mcp_routes)
        self._project(identity, call_id, remembered, "end", _status_outcome(update["status"]))
        self._observe_snapshot_end(identity, call_id, remembered, update)

    def _observe_snapshot_start(self, identity: dict, call_id: str | None,
                                name: str | None, arguments: object) -> None:
        if identity and call_id and name in self.session_tools:
            self._session_starts.add((identity["sessionId"], call_id))
            # A mounted snapshot call keeps its native input beside the shared
            # facts; the driver verifies it against the signed ledger once the
            # run's stream has ended.
            self.snapshot_calls.observe(identity, call_id, name,
                                        arguments=arguments, started=True)

    def _observe_snapshot_end(self, identity: dict, call_id: str | None,
                              name: str | None, update: dict) -> None:
        if not identity or not call_id or name not in self.session_tools:
            return
        result = update.get("rawOutput")
        if not isinstance(result, (str, dict)):
            # A failed MCP page arrives as the text of the update's content blocks.
            result = _content_text(update)
        self.snapshot_calls.observe(identity, call_id, name, result=result, completed=True,
                                    ok=update.get("status") == "completed")

    def _project(self, identity: dict, call_id: str | None, name: str | None,
                 phase: str, outcome: str) -> None:
        if identity and call_id and name:
            key = (identity["sessionId"], call_id)
            if phase == "start":
                self._names.setdefault(key, name)
            event = normalize_tool_event(HARNESS, {
                "nativeIdentity": identity, "callId": call_id, "toolName": name,
                "phase": phase, "outcome": outcome})
            self.evidence.observe(event)
            return
        self._incomplete(identity, call_id, name, phase)

    def _incomplete(self, identity: dict, call_id: str | None, name: str | None,
                    phase: str | None) -> None:
        self.evidence.observe_incomplete(HARNESS, {
            "nativeIdentity": dict(identity), "callId": call_id, "toolName": name, "phase": phase})

    @property
    def tool_calls(self) -> int:
        """Observed unique call starts, for the receipt's cumulative count."""
        return self.evidence.tool_calls

    @property
    def session_tool_calls(self) -> int:
        """Observed starts of mounted snapshot service calls, verbatim."""
        return len(self._session_starts)

    def finish(self, stream_complete: bool, *,
               exclude_calls=None, verified_session_calls=()) -> dict:
        """Close the collector and return the receipt's ``toolEvidence`` package.

        ``stream_complete`` is true only when the native stream drained to EOF, every root
        turn ended, and the owned process stopped confirmed. The collector keeps its facts
        verbatim either way; ``exclude_calls`` names the verified delivery calls as the
        collector's own full ``(canonical nativeIdentity, callId)`` keys, and
        ``verified_session_calls`` names the mounted snapshot calls whose signed ledger
        receipts the driver verified in both directions.
        """
        return self.evidence.finish(list(self.roots), stream_complete is True,
                                    exclude_calls=exclude_calls,
                                    verified_session_calls=verified_session_calls)


# -- the activity projection -----------------------------------------------------------


class AntigravityActivity:
    """Bounded, metadata-only phase projection from the ACP update stream.

    It keeps only what :mod:`hey_my_buddy.protocol.activity` allows: a phase, timestamps,
    an event ordinal, the last tool name and non-negative counts. Prompts, tool arguments,
    outputs, credentials and reasoning never enter it; the last tool name is the canonical
    ``name`` of a tool frame, never its human ``title``, which for ``run_command`` is the
    command line itself; the shared
    :class:`~hey_my_buddy.protocol.activity.ActivityPublisher` owns validation, live
    publication and throttling. The session's bookkeeping kinds move no phase.
    """

    def __init__(self, session_id: str | None = None,
                 mcp_routes: Mapping[tuple[str, str], str] = ()):
        self.session_id = session_id if isinstance(session_id, str) else None
        self._mcp_routes: dict[tuple[str, str], str] = dict(mcp_routes)
        self.phase = "starting"
        self.event_seq = 0
        self.observed_at = _now()
        self.last_native_activity_at: str | None = None
        self.last_tool_activity_at: str | None = None
        self.tool_name: str | None = None
        self.counts = {"modelTurns": 0, "toolCalls": 0}
        self._seen_calls: set[tuple[str, str]] = set()

    def note_prompt(self) -> None:
        """The prompt was sent: the turn is waiting for the model, nothing more."""
        self.counts["modelTurns"] += 1
        self.phase = "waiting-model"
        self.observed_at = _now()

    def note(self, message: dict, ordinal: int) -> bool:
        """Fold one native message in; return whether the phase changed."""
        self.event_seq = min(max(self.event_seq, ordinal), MAX_EVENT_SEQ)
        self.last_native_activity_at = _now()
        previous = self.phase
        if isinstance(message, dict):
            params = message.get("params")
            if message.get("method") == "session/update" and isinstance(params, dict):
                update = params.get("update")
                kind = update.get("sessionUpdate") if isinstance(update, dict) else None
                if kind in ("agent_message_chunk", "agent_thought_chunk", "plan"):
                    self.phase = "streaming-model"
                elif kind == "tool_call":
                    session, call_id = params.get("sessionId"), update.get("toolCallId")
                    if isinstance(session, str) and isinstance(call_id, str) and (session, call_id) not in self._seen_calls:
                        self._seen_calls.add((session, call_id))
                        self.counts["toolCalls"] += 1
                    self.phase = "tool-running"
                    name, _ = resolve_mcp_tool(_bounded_text(update.get("name")),
                                               update.get("rawInput"), self._mcp_routes)
                    if name:
                        self.tool_name = native_tool_name(name)
                    self.last_tool_activity_at = _now()
                elif kind == "tool_call_update" and isinstance(update.get("status"), str) \
                        and update["status"] in _TERMINAL_STATUS:
                    self.phase = "streaming-model"
                    self.last_tool_activity_at = _now()
        self.observed_at = _now()
        return self.phase != previous

    def payload(self) -> dict:
        return {
            "phase": self.phase,
            "observedAt": self.observed_at,
            "eventSeq": self.event_seq,
            "nativeSessionId": self.session_id,
            "lastNativeActivityAt": self.last_native_activity_at,
            "lastToolActivityAt": self.last_tool_activity_at,
            "toolName": self.tool_name,
            "counts": dict(self.counts),
        }


# -- the micro task root-turn evidence -------------------------------------------------


class RootTurnEvidence:
    """Only signed results inside the admitted root session can count.

    The trusted root identity is the driver's own ``session/new`` or ``session/resume``
    receipt; the turn is the prompt (and any steered prompt the driver sent on the same
    connection), and its end is the last prompt response's stop reason — never an observed
    frame. This tracker owns the inquiry channel's authority: an answer counts only through
    a verified ``hey_my_buddy_answer_inquiry`` receipt. The first verified finish result
    fixes the turn's answer for good: every root tool call after it — and a finish call
    repeated before any result — is a bounded retained fact in the provenance, never a
    second result and never a failed turn. Child or foreign sessions never match — the
    projection keeps their tool facts, and they contribute no turn evidence.
    """

    def __init__(self, session_id: str, tool_name: str, bridge: dict, *,
                 answer_name: str | None,
                 validate_outcome, mounted_tools: tuple[str, ...] | list[str],
                 on_answer=None, on_finish_receipt=None,
                 mcp_routes: Mapping[tuple[str, str], str] = ()):
        self.session_id, self.tool_name, self.bridge = session_id, tool_name, bridge
        self.answer_name = answer_name
        self.on_answer = on_answer
        self.validate_outcome = validate_outcome
        self._mcp_routes: dict[tuple[str, str], str] = dict(mcp_routes)
        #: Called once, the moment a finish receipt verifies and becomes this turn's fixed
        #: answer. The driver publishes the acceptance the session-tools bridge reads, so a
        #: repeated finish call is answered with the truth instead of a second receipt.
        self.on_finish_receipt = on_finish_receipt
        #: The bare session tools this run actually mounted — a required, caller-provided
        #: set with no default.
        self.mounted_tools = tuple(mounted_tools)
        self.call_id: str | None = None
        self.call_ordinal: int | None = None
        self.result_ordinal: int | None = None
        self.receipt: dict | None = None
        self.finish_failed = False
        self.stop_reason: str | None = None
        self.settled_ordinal: int | None = None
        #: Root tool calls the root made after its finish was fixed: after the accepted
        #: receipt every later call, and before any result a repeated finish call. Each is a
        #: bounded fact — never a second result.
        self.post_finish_calls: list[dict] = []
        #: Root-session calls whose result carried verified delivery evidence.
        self.verified_delivery_calls: set[str] = set()
        self.answer_calls: dict[str, dict] = {}
        self._terminal_answer: deque = deque()

    @property
    def finishing(self) -> bool:
        """The root has called its finish tool: no further Host question is steered in."""
        return self.call_id is not None or self.finish_failed or self.receipt is not None

    # -- the one observed surface -------------------------------------------------
    def observe(self, message: dict, ordinal: int) -> None:
        """Fold one session/update in; protocol violations raise NativeError."""
        params = message.get("params") if isinstance(message, dict) else None
        if not isinstance(params, dict) or params.get("sessionId") != self.session_id:
            return
        update = params.get("update")
        if not isinstance(update, dict):
            return
        kind = update.get("sessionUpdate")
        call_id = _bounded_text(update.get("toolCallId"))
        # The canonical ``name`` is matched; the human ``title`` beside it never is.
        name, _ = resolve_mcp_tool(_bounded_text(update.get("name")),
                                   update.get("rawInput"), self._mcp_routes)
        if kind == "tool_call":
            if name == self.tool_name:
                self._schedule_finish(call_id, ordinal)
            elif name == self.answer_name and self.answer_name is not None:
                self._schedule_session_tool(call_id)
            elif self.receipt is not None:
                # The accepted receipt is this turn's answer, so any later root tool call is
                # a retained fact, never a second result.
                self._post_finish_fact(name, call_id)
            return
        if kind != "tool_call_update":
            return
        if self.call_id is not None and call_id == self.call_id:
            self._finish_result(update, ordinal)
        elif call_id in self.answer_calls:
            self._answer_result(update, call_id)

    # -- settlement (the driver's own prompt receipt, never an observed frame) -----
    def settle(self, ordinal: int, stop_reason: object) -> None:
        """The prompt returned: the one turn end this tracker accepts."""
        if not isinstance(stop_reason, str) or not stop_reason:
            raise NativeError("invalid-protocol", "the native prompt returned no stop reason")
        if self.receipt is None:
            if self.finish_failed:
                raise NativeError("finish-tool-failed", "the native root turn ended without a successful finish tool retry")
            raise NativeError("missing-finish", "the native root turn completed without an accepted finish tool")
        self.stop_reason, self.settled_ordinal = stop_reason, ordinal

    def verified_delivery(self) -> frozenset:
        """The verified delivery calls, as the collector's own full call keys."""
        identity = canonical_json({"sessionId": self.session_id})
        return frozenset((identity, call_id) for call_id in self.verified_delivery_calls)

    def provenance(self, *, close_ordinal: int, event_count: int, steered_prompts: int = 0) -> dict:
        """The ordered native evidence of the accepted finish, as one fact dict.

        Every field is evidence this ACP carrier actually produced: the root's finish call,
        its completed verified result inside the admitted turn, the last prompt's
        settlement, and the acknowledged session close that only happens after all of them.
        The ACP prompt turn carries no native turn id, so none is claimed; the call identity
        and the ordinals are the ordered proof. ``steeredPrompts`` counts the concurrent
        prompts the driver sent into this same turn to deliver Host questions, whose usage
        the attempt's total also carries.
        """
        return {
            "version": 1,
            "harness": HARNESS, "tool": "hey_my_buddy_finish_turn", "nativeTool": self.tool_name,
            "turnEnd": "completed", "stopReason": self.stop_reason, "rootSessionMatched": True,
            "nativeSessionId": self.session_id, "toolCallId": self.call_id,
            "receiptId": self.receipt["receiptId"], "receiptVerified": True,
            "callOrdinal": self.call_ordinal, "resultOrdinal": self.result_ordinal,
            "settledOrdinal": self.settled_ordinal, "sessionCloseOrdinal": close_ordinal,
            "nativeEventCount": event_count, "sessionClose": "acknowledged",
            "steeredPrompts": steered_prompts,
            "postFinishToolCalls": {"count": len(self.post_finish_calls),
                                    "records": list(self.post_finish_calls)},
        }

    # -- internals -------------------------------------------------------------
    def _schedule_finish(self, call_id: str | None, ordinal: int) -> None:
        if self.receipt is not None or self.call_id is not None:
            # A finish call repeated after the accepted receipt — or before the first
            # call's result — is a retained fact; the first call's verified result stays
            # the turn's only answer.
            self._post_finish_fact(self.tool_name, call_id)
            return
        if call_id is None:
            raise NativeError("invalid-provenance", "the root finish call has no identity")
        self.call_id, self.call_ordinal = call_id, ordinal

    def _schedule_session_tool(self, call_id: str | None) -> None:
        if call_id is None or call_id in self.answer_calls:
            raise NativeError("invalid-provenance", "the root session-tool call has no usable identity")
        self.answer_calls[call_id] = {"result": None}

    def _finish_result(self, update: dict, ordinal: int) -> None:
        status = update.get("status")
        if status == "failed":
            self._retry_failed_finish()
            return
        if status != "completed":
            return  # pending/in_progress: the call is still running
        if self.receipt is not None:
            raise NativeError("finish-tool-failed", "the native finish result was duplicate")
        content = _content_text(update)
        if refusal_shaped(content):
            # Verified before any retryable ordinary-error path: a forged, tampered or
            # wrong-tool envelope can never slip through as a plain retryable failure.
            verify_tool_refusal(content, self.bridge, self.tool_name, self.mounted_tools,
                                separator=MCP_SEPARATOR)
            self.verified_delivery_calls.add(self.call_id)
            self._retry_failed_finish()
            return
        if content is None:
            raise NativeError("invalid-finish",
                              "the completed finish tool result carried no verifiable receipt content")
        self.receipt = verify_receipt(content, self.bridge, self.validate_outcome)
        self.verified_delivery_calls.add(self.call_id)
        self.result_ordinal = ordinal
        if self.on_finish_receipt is not None:
            self.on_finish_receipt(self.receipt)

    def _retry_failed_finish(self) -> None:
        # Native schema validation, MCP isError responses and verified signed refusal
        # envelopes delivered inside a completed native result are ordinary tool failures.
        # Keep the turn alive so the root can correct its arguments; an already accepted
        # receipt can never be replaced.
        if self.receipt is not None:
            raise NativeError("finish-tool-failed", "the native finish tool failed after an accepted receipt")
        self.finish_failed = True
        self.call_id, self.call_ordinal = None, None

    def _post_finish_fact(self, name: str | None, call_id: str | None) -> None:
        # One bounded identifier pair per later root call; arguments, outputs and raw
        # frames never enter evidence.
        self.post_finish_calls.append({
            "toolName": name if name else "<unknown>",
            "toolCallId": call_id,
        })

    def _retain_terminal(self, call_id: str) -> None:
        self._terminal_answer.append(call_id)
        while len(self._terminal_answer) > MAX_RETAINED_INQUIRY_CALLS:
            self.answer_calls.pop(self._terminal_answer.popleft(), None)

    def _answer_result(self, update: dict, call_id: str) -> None:
        """Import one answer tool result under root-turn authority."""
        call = self.answer_calls[call_id]
        if call["result"] is not None:
            raise NativeError("invalid-provenance", "the native inquiry-answer call produced a duplicate terminal result")
        status = update.get("status")
        if status == "failed":
            call["result"] = "tool-error"
            self._retain_terminal(call_id)
            return
        if status != "completed":
            return
        content = _content_text(update)
        if refusal_shaped(content):
            verify_tool_refusal(content, self.bridge, self.answer_name, self.mounted_tools,
                                separator=MCP_SEPARATOR)
            call["result"] = "tool-refusal"
            self._retain_terminal(call_id)
            self.verified_delivery_calls.add(call_id)
            return
        if content is None:
            raise NativeError("invalid-inquiry-receipt", "the native inquiry-answer result carried no receipt content")
        receipt = verify_inquiry_receipt(content, self.bridge, "inquiry-answer")
        call["result"] = "receipt-verified"
        self._retain_terminal(call_id)
        self.verified_delivery_calls.add(call_id)
        if self.on_answer is not None:
            self.on_answer(receipt, call_id)


def text_blocks(value: object) -> list[str]:
    """The text of the ACP content blocks, without interpreting prose.

    A message-chunk update carries one content block; a tool result carries an array of
    them. Both shapes reduce to their text blocks here — anything else (absent, empty,
    non-text) contributes nothing, and no prose is interpreted.
    """
    blocks = value if isinstance(value, list) else [value] if isinstance(value, dict) else []
    texts: list[str] = []
    for block in blocks:
        inner = block.get("content") if isinstance(block, dict) and block.get("type") == "content" else block
        if isinstance(inner, dict) and inner.get("type") == "text" and isinstance(inner.get("text"), str):
            texts.append(inner["text"])
    return texts


def _content_text(update: dict) -> str | None:
    """The one bounded text block of a tool result, without interpreting prose.

    The signed receipt or refusal envelope is the result's text block. Anything else —
    absent, empty, or non-text — is ``None``, and the caller treats it as no verifiable
    content.
    """
    blocks = text_blocks(update.get("content"))
    return blocks[0] if blocks else None


# -- the permission policy of one run's level ------------------------------------------


#: The decision basis of an allowance; every other basis names a refusal.
ALLOWED = "allow_once"
#: The native write tools whose target path decides an ``accept-edits`` allowance.
WRITE_TOOLS = ("write_file", "edit_file", "multi_edit_file")
_COMMAND_TOOL = "run_command"


def _option_kind_allow_once(params) -> str | None:
    """The ``allow_once`` option id, or ``None`` when the request offers none."""
    options = params.get("options") if isinstance(params, dict) else None
    for option in options if isinstance(options, list) else ():
        if isinstance(option, dict) and option.get("kind") == "allow_once" \
                and isinstance(option.get("optionId"), str) and option["optionId"]:
            return option["optionId"]
    return None


class AntigravityPermissionPolicy(PermissionPolicy):
    """Answers ``session/request_permission`` by the run's permission level.

    An allowance only ever selects the agent's ``allow_once`` option (ADR-037 decision 5):
    ``allow_always`` would let the agent keep the allowance in the user's own settings,
    which the blackboard never rewrites (ADR-030), and an option of an unknown kind is never
    selected. Until :meth:`arm` names what this run mounted, the policy refuses everything;
    a request that matches nothing falls to the shared reject-only rule. The counters keep
    the refusals apart from the allowances, because only a refusal is attention.
    """

    def __init__(self):
        super().__init__()
        self.allowances = 0
        self.refusals = 0
        self._allow_all = False
        self._tools: frozenset[str] = frozenset()
        self._mcp_routes: dict[tuple[str, str], str] = {}
        self._commands = False
        self._writes = False
        self._cwd: Path | None = None

    def arm(self, *, tools=(), mcp_routes: Mapping[tuple[str, str], str] = (),
            commands: bool = False, writes: bool = False, cwd: str | None = None) -> None:
        """Name what this run mounted and what its level lets the agent do."""
        self._tools = frozenset(tools)
        self._mcp_routes = dict(mcp_routes)
        self._commands = commands
        self._writes = writes
        self._cwd = Path(cwd).resolve() if cwd is not None else None

    def allow_everything(self) -> None:
        """The ``full`` level: the agent was started with permissions skipped."""
        self._allow_all = True

    def decide(self, params, *, operation: str):
        # The shared rule validates the request and names its own refusal; an allowance
        # needs a well-formed request, an ``allow_once`` option and this level's permit.
        refusal, basis = super().decide(params, operation=operation)
        option = _option_kind_allow_once(params)
        if not basis.startswith("malformed request") and option is not None and self._permits(params):
            self.allowances += 1
            return {"outcome": "selected", "optionId": option}, ALLOWED
        self.refusals += 1
        return refusal, basis

    def _permits(self, params: dict) -> bool:
        if self._allow_all:
            return True
        tool = params.get("toolCall")
        raw_name = tool.get("name") if isinstance(tool, dict) else None
        raw_input = tool.get("rawInput") if isinstance(tool, dict) else None
        name, _ = resolve_mcp_tool(raw_name if isinstance(raw_name, str) and raw_name else None,
                                   raw_input, self._mcp_routes)
        if not isinstance(name, str) or not name:
            return False
        if name in self._tools:
            return True
        if self._commands and name == _COMMAND_TOOL:
            return True
        return self._writes and name in WRITE_TOOLS and self._inside_workspace(params)

    def _inside_workspace(self, params: dict) -> bool:
        """Every target the request names resolves inside this turn's working directory.

        The installed agent names a file tool's target twice (Antigravity CLI 1.5.22): as
        the PascalCase ``Path`` of its raw input and as the lowercase ``path`` of each of
        its ``locations``. Both are read and neither may be missing or empty; a target that
        is not a non-empty string is never assumed to be inside.
        """
        if self._cwd is None:
            return False
        tool = params.get("toolCall")
        raw = tool.get("rawInput") if isinstance(tool, dict) else None
        path = raw.get("Path") if isinstance(raw, dict) else None
        locations = tool.get("locations") if isinstance(tool, dict) else None
        if not isinstance(path, str) or not path or not isinstance(locations, list) or not locations:
            return False
        targets = [path]
        for location in locations:
            target = location.get("path") if isinstance(location, dict) else None
            if not isinstance(target, str) or not target:
                return False
            targets.append(target)
        try:
            for target in targets:
                path = Path(target).expanduser()
                resolved = (path if path.is_absolute() else self._cwd / path).resolve()
                if resolved != self._cwd and self._cwd not in resolved.parents:
                    return False
        except (OSError, RuntimeError, ValueError):
            return False
        return True


__all__ = [
    "ALLOWED", "HARNESS", "MCP_SEPARATOR", "UPDATE_KINDS", "WRITE_TOOLS",
    "AntigravityActivity", "AntigravityPermissionPolicy", "AntigravityToolFacts", "NativeError",
    "RootTurnEvidence", "model_responded", "resolve_mcp_tool", "text_blocks",
    "verify_inquiry_receipt", "verify_receipt", "verify_tool_refusal",
]
