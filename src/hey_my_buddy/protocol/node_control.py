"""Portable execution-node contracts and their bounded wire facts.

The registering service authenticates callers in its admission hook before
decoding a request. NodeExecutionSink belongs on a private local IPC runtime.
"""
import codecs
from collections.abc import Iterator
from functools import lru_cache
import hashlib
import math
import re

import c_two as cc
from c_two import error as rpc_error
from fastdb4py.payload import Builder, BuildPolicy, CompiledSpec, Payload

from ..json_codec import canonical_json, decode_strict_json
from .contracts import CONTRACT_VERSION
from .schemas import INQUIRY_ID_PATTERN, MAX_QUESTION_BYTES, SHA256_PATTERN


MAX_CONTROL_BYTES = 1024 * 1024
MAX_CHUNK_BYTES = 1024 * 1024
CALL_ID_PATTERN = r"^[A-Za-z0-9_-]{1,128}$"
CALL_ID_SEPARATOR = "_"
BOARD_ID_METADATA = "board-id"
UUID_PATTERN = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
MAX_I64 = (1 << 63) - 1
MAX_TEXT_BYTES = 16 * 1024
MAX_FACT_ITEMS = 1024
MAX_SECONDS = 7 * 24 * 60 * 60
MAX_WAIT_MS = 120_000


def _payload_spec(**entries: str) -> dict:
    return {
        "schema": "fastdb.payload.v1",
        "profile": "record.v1",
        "entries": [
            {"id": name, "cardinality": "one", "type": {"kind": kind, "nullable": False}}
            for name, kind in entries.items()
        ],
        "components": [],
    }


ENVELOPE_SPEC = _payload_spec(json_utf8="str")
CHUNK_SPEC = _payload_spec(seq="u32", data="bytes")
HINT_SPEC = _payload_spec(seq="u32")


@lru_cache(maxsize=3)
def _compiled_spec(source: str) -> CompiledSpec:
    # CompiledSpec serializes access to its native handle. Builders stay in
    # the thread that creates them, including when two cache misses overlap.
    return CompiledSpec.compile(source.encode("utf-8"))


_ENVELOPE_SOURCE = canonical_json(ENVELOPE_SPEC)
_CHUNK_SOURCE = canonical_json(CHUNK_SPEC)
_HINT_SOURCE = canonical_json(HINT_SPEC)


def _finish(builder: Builder) -> Payload:
    with builder.freeze() as plan:
        return plan.execute(BuildPolicy.ALLOW_STAGING).payload


def _bounded_size(length: int, limit: int, field: str) -> None:
    if length > limit:
        raise ValueError(f"{field} exceeds {limit} bytes")


def _check_seq(seq: int) -> None:
    if type(seq) is not int or not 0 <= seq < 2**32:
        raise ValueError("seq must be an unsigned 32-bit integer")


def encode_envelope(fact: dict) -> Payload:
    """Build a caller-owned payload from a JSON object."""
    if not isinstance(fact, dict):
        raise ValueError("envelope must be a JSON object")
    raw = canonical_json(fact).encode("utf-8")
    _bounded_size(len(raw), MAX_CONTROL_BYTES, "json_utf8")
    with Builder.create(_compiled_spec(_ENVELOPE_SOURCE)) as builder:
        builder.entry_begin(0, 1).value_str_bytes(raw)
        return _finish(builder)


def decode_envelope(payload: Payload) -> dict:
    """Copy and parse a bound envelope. The caller retains payload ownership."""
    with payload.entry_view(0) as entry, entry.at(0) as field, field.acquire() as access:
        with access.memoryview() as raw:
            _bounded_size(raw.nbytes, MAX_CONTROL_BYTES, "json_utf8")
            text = codecs.decode(raw, "utf-8")
    try:
        fact = decode_strict_json(text)
    except RecursionError as error:
        raise ValueError("envelope JSON is nested too deeply") from error
    if not isinstance(fact, dict):
        raise ValueError("envelope must be a JSON object")
    return fact


def encode_chunk(seq: int, data: bytes) -> Payload:
    _check_seq(seq)
    if not isinstance(data, bytes):
        raise ValueError("data must be bytes")
    _bounded_size(len(data), MAX_CHUNK_BYTES, "data")
    with Builder.create(_compiled_spec(_CHUNK_SOURCE)) as builder:
        builder.entry_begin(0, 1).value_u32(seq)
        builder.entry_begin(1, 1).value_bytes(data)
        return _finish(builder)


def decode_chunk(payload: Payload) -> tuple[int, bytes]:
    with payload.entry_view(0) as entry, entry.at(0) as field:
        seq = field.get_u32()
    with payload.entry_view(1) as entry, entry.at(0) as field, field.acquire() as access:
        with access.memoryview() as raw:
            _bounded_size(raw.nbytes, MAX_CHUNK_BYTES, "data")
            return seq, raw.tobytes()


def encode_hint(seq: int) -> Payload:
    _check_seq(seq)
    with Builder.create(_compiled_spec(_HINT_SOURCE)) as builder:
        builder.entry_begin(0, 1).value_u32(seq)
        return _finish(builder)


def decode_hint(payload: Payload) -> int:
    with payload.entry_view(0) as entry, entry.at(0) as field:
        return field.get_u32()


def node_transport_failed(error: rpc_error.CCBaseError) -> bool:
    """Classify SDK transport loss separately from an individual call deadline."""
    if isinstance(error, rpc_error.CoreError):
        return error.category == "transport" and error.code != rpc_error.ErrorCode.CallDeadlineExceeded
    return isinstance(error, (
        rpc_error.ResourceNotFound, rpc_error.ResourceUnavailable, rpc_error.ResourceClosed,
        rpc_error.ResourceRemoved, rpc_error.RouteConflict, rpc_error.IdentityMismatch,
    ))


def validate_call_id(call_id: str, *, board_id: str) -> None:
    """Check ownership against the authenticated board before keyed admission."""
    if not isinstance(call_id, str) or not re.fullmatch(CALL_ID_PATTERN, call_id):
        raise ValueError("invalid call_id")
    prefix = f"{board_id}{CALL_ID_SEPARATOR}"
    if not call_id.startswith(prefix) or len(call_id) == len(prefix):
        raise ValueError("call_id must start with the authenticated boardId followed by '_' and a suffix")


def validate_node_identity(board_id: str, node_id: str) -> None:
    for field, value in (("boardId", board_id), ("nodeId", node_id)):
        _validate_value(value, "uuid", field)


def _record(required: dict, optional: dict | None = None) -> dict:
    return {"required": required, "optional": {} if optional is None else optional}


_NODE = {"boardId": "uuid", "nodeId": "uuid"}
_ATTEMPT = {**_NODE, "taskId": "uuid", "attemptId": "uuid", "generation": "positive"}
_ACK = _record({"accepted": "bool"})
_FILE = _record({"path": "text", "sha256": "sha256"})
_SESSION = _record({"harness": "text", "sessionId": "text"})
_SNAPSHOT = _record({"sha256": "sha256"})
_ROUND_ANSWER = _record({**_ATTEMPT, "round": "nonnegative", "answer": _SNAPSHOT})
_FEEDBACK = _record({"feedback": _SNAPSHOT})
_ARCHIVE = {"receiptSha256": "sha256", "archiveSha256": "sha256", "archiveBytes": "nonnegative"}
_STOP = {"reason": "text", "force": "bool", "graceSeconds": "seconds",
         "stopInitiator": "text", "stopPurpose": "text"}
_PROGRESS = {
    "identityConfirmed": "bool", "liveEndpoint": "text", "processIdentity": _FILE,
    "waitingReason": "text", "waitingHintSeq": "u32", "probeUnknown": "bool", "progress": _FILE,
    "phase": "text", "message": "text",
}
_LAUNCH = {"command": ["argument"], "startupFile": _FILE, "executionInput": _FILE, "cwd": "text",
           "budgetSeconds": "seconds", "graceSeconds": "seconds", "envFile": _FILE}
_ARCHIVE_REQUEST = _record({**_ATTEMPT, "archiveSha256": "sha256"})
_ID_PATTERNS = {"uuid": UUID_PATTERN, "sha256": SHA256_PATTERN, "inquiryId": INQUIRY_ID_PATTERN}

# JSON fields at the request and response boundary. A None side has no
# envelope because it is a stream item, a topic delivery or no input.
NODE_FACT_SCHEMAS = {
    "node_info": {
        "request": _record(_NODE),
        "response": _record({**_NODE, "nodeAlias": "text", "capacity": "nonnegative"},
                            {"runtimeIdentity": "text", "runtime": "text", "pid": "positive", "activeCount": "nonnegative",
                             "platform": "text", "arch": "text"}),
    },
    "node_stop": {
        "request": _record(_NODE, {"drainSeconds": "seconds", "reason": "text", "requireIdle": "bool"}),
        "response": _record({"accepted": "bool"}, {"activeCount": "nonnegative", "stopped": "bool"}),
    },
    "dispatch_attempt": {
        "request": _record({**_ATTEMPT, "requestSha256": "sha256"}, _LAUNCH),
        "response": _record({**_ATTEMPT, "requestSha256": "sha256", "status": "text"},
                            {**_ARCHIVE, "errorCode": "text", "retryAfterMs": "nonnegative",
                             "stopped": "bool", "stopReason": "text"}),
    },
    "query_attempt": {
        "request": _record(_ATTEMPT),
        "response": _record(
            {**_ATTEMPT, "status": "text", "stopped": "bool"},
            {**_ARCHIVE, **_PROGRESS, "requestSha256": "sha256", "stopReason": "text",
             "cancelRequested": "bool", "stopInitiator": "text", "force": "bool", "exitCode": "integer"},
        ),
    },
    "cancel_attempt": {
        "request": _record(_ATTEMPT, _STOP),
        "response": _record({"accepted": "bool"}, {"status": "text", "stopped": "bool",
                                                   "stopReason": "text", "tombstoned": "bool"}),
    },
    "send_inquiry": {
        "request": _record(_ATTEMPT, {"mode": ("observe", "question"), "inquiryId": "inquiryId",
                                     "question": "question", "timeoutMs": "inquiryMs",
                                     "waitMs": "waitMs", "observeLimit": "observeLimit", "fields": ["text"]}),
        "response": _record({"accepted": "bool"}, {"resultFile": _FILE}),
    },
    "pull_archive": {"request": _ARCHIVE_REQUEST, "response": None},
    "cleanup_archive": {
        "request": _ARCHIVE_REQUEST,
        "response": _record({"accepted": "bool"}, {"status": "text", "alreadyCleaned": "bool"}),
    },
    "discover_harnesses": {
        "request": _record(_NODE, {"harness": "text", "manualPath": "text",
                                  "refresh": "bool", "includeCatalog": "bool", "searchPath": "text"}),
        "response": _record({"harnesses": [_record({"harness": "text", "available": "bool"})]},
                            {"resultFile": _FILE}),
    },
    "delete_sessions": {
        "request": _record({**_NODE, "sessions": [_SESSION]}),
        "response": _record({"deleted": [_SESSION]}),
    },
    "node_changed": {"request": None, "response": None},
    "submit_progress": {
        "request": _record(_ATTEMPT, _PROGRESS),
        "response": _ACK,
    },
    "submit_result": {
        "request": _record({**_ATTEMPT, "receipt": _FILE}, {"artifacts": [_FILE]}),
        "response": _ACK,
    },
    "harness_prepare": {
        "request": _record(
            {**_ATTEMPT, "commandId": "text"},
            {"retry": "bool", "failedOnly": "bool", "healthRevision": "nonnegative"},
        ),
        "response": _record({"harness": "harnessHealth"}, {"retry": "bool"}),
    },
    "cancel_state": {
        "request": _record(_ATTEMPT),
        "response": _record({"cancelRequested": "bool"}, _STOP),
    },
    "maintenance_answer": {"request": _ROUND_ANSWER, "response": _FEEDBACK},
    "profile_answer": {"request": _ROUND_ANSWER, "response": _FEEDBACK},
}


def _validate_value(value: object, rule: object, field: str) -> None:
    if isinstance(rule, dict):
        _validate_record(value, rule, field)
        return
    if isinstance(rule, list):
        if not isinstance(value, list):
            raise ValueError(f"{field} must be an array")
        if len(value) > MAX_FACT_ITEMS:
            raise ValueError(f"{field} exceeds {MAX_FACT_ITEMS} items")
        for index, item in enumerate(value):
            _validate_value(item, rule[0], f"{field}[{index}]")
        return
    if isinstance(rule, tuple):
        valid = value in rule
    elif rule in _ID_PATTERNS:
        valid = isinstance(value, str) and re.fullmatch(_ID_PATTERNS[rule], value)
    elif rule in ("text", "question", "argument"):
        valid = isinstance(value, str) and (bool(value) or rule == "argument") and "\0" not in value
        if valid:
            limit = MAX_QUESTION_BYTES if rule == "question" else MAX_TEXT_BYTES
            _bounded_size(len(value.encode("utf-8")), limit, field)
    elif rule in ("positive", "nonnegative", "integer", "u32", "waitMs", "inquiryMs", "observeLimit"):
        minimum = {"positive": 1, "integer": -MAX_I64 - 1, "inquiryMs": 100, "observeLimit": 1}.get(rule, 0)
        maximum = {"u32": 2**32 - 1, "waitMs": MAX_WAIT_MS, "inquiryMs": 5000, "observeLimit": 256}.get(rule, MAX_I64)
        valid = type(value) is int and minimum <= value <= maximum
    elif rule == "seconds":
        valid = type(value) in (int, float) and 0 <= value <= MAX_SECONDS and math.isfinite(value)
    elif rule == "bool":
        valid = type(value) is bool
    elif rule == "harnessHealth":
        valid = value is None or isinstance(value, dict)
    else:
        raise AssertionError(f"unknown field rule {rule!r}")
    if not valid:
        raise ValueError(f"invalid {field} ({rule})")


def _validate_record(value: object, schema: dict, name: str) -> None:
    if not isinstance(value, dict):
        raise ValueError(f"{name} must be a JSON object")
    required = schema["required"]
    fields = required | schema["optional"]
    unknown = value.keys() - fields.keys()
    if unknown:
        raise ValueError(f"unknown fields in {name}: {', '.join(sorted(unknown))}")
    missing = required.keys() - value.keys()
    if missing:
        raise ValueError(f"missing fields in {name}: {', '.join(sorted(missing))}")
    for field, item in value.items():
        _validate_value(item, fields[field], f"{name}.{field}")


def _decode_fact(method: str, direction: str, payload: Payload) -> dict:
    schema = NODE_FACT_SCHEMAS[method][direction]
    if schema is None:
        raise ValueError(f"{method} has no JSON {direction}")
    fact = decode_envelope(payload)
    _validate_record(fact, schema, f"{method}.{direction}")
    return fact


def decode_request(method: str, payload: Payload, *, board_id: str) -> dict:
    """Decode an inbound fact and bind it to the authenticated board."""
    fact = _decode_fact(method, "request", payload)
    if fact["boardId"] != board_id:
        raise ValueError("request boardId does not match the authenticated board")
    if method == "dispatch_attempt":
        validate_launch(fact)
    if method == "send_inquiry":
        ask = fact.get("mode", "question" if "question" in fact else "observe") == "question"
        if ask and ("inquiryId" not in fact or not fact.get("question", "").strip()):
            raise ValueError("a question requires inquiryId and a nonblank question")
        if not ask and "question" in fact:
            raise ValueError("observe mode cannot carry a question")
    return fact


def validate_launch(fact: dict) -> None:
    if "executionInput" in fact:
        if fact.keys() & {"command", "cwd", "startupFile", "envFile", "budgetSeconds"}:
            raise ValueError("local execution input carries its own launch material")
        if fact["requestSha256"] != dispatch_request_digest(fact):
            raise ValueError("local execution input does not bind the dispatch digest")
    elif "command" in fact:
        if not fact["command"] or not fact["command"][0]:
            raise ValueError("command must start with an executable")
    elif "startupFile" not in fact and "executionInput" not in fact:
        raise ValueError("dispatch requires launch material")


def dispatch_request_digest(fact) -> str:
    immutable = {name: value for name, value in fact.items() if name != "requestSha256"}
    return hashlib.sha256(canonical_json(immutable).encode()).hexdigest()


def decode_startup(raw: bytes) -> dict:
    _bounded_size(len(raw), MAX_CONTROL_BYTES, "startupFile")
    fact = decode_strict_json(raw)
    _validate_record(fact, _record({"command": ["argument"]},
                                   {key: _LAUNCH[key] for key in ("cwd", "budgetSeconds", "graceSeconds", "envFile")}),
                     "startupFile")
    validate_launch(fact)
    return fact


def decode_response(method: str, payload: Payload) -> dict:
    """Decode and validate a unary reply from the declared resource."""
    return _decode_fact(method, "response", payload)


def decode_sink_response(method: str, payload: Payload) -> dict:
    from ..errors import BoardError

    fact = decode_envelope(payload)
    if set(fact) == {"error"}:
        error = fact["error"]
        raise BoardError(error["code"], error["message"], **error.get("details", {}))
    _validate_record(fact, NODE_FACT_SCHEMAS[method]["response"], f"{method}.response")
    return fact


@cc.crm(namespace="hey.my.buddy.node", version=CONTRACT_VERSION)
class NodeControl:
    """Board-to-node operations over local IPC or the isolated node relay."""

    @cc.read
    @cc.transfer(input=ENVELOPE_SPEC, output=ENVELOPE_SPEC)
    def node_info(self, request: Payload) -> Payload:
        ...

    @cc.transfer(input=ENVELOPE_SPEC, output=ENVELOPE_SPEC)
    def node_stop(self, request: Payload) -> Payload:
        ...

    @cc.transfer(input=ENVELOPE_SPEC, output=ENVELOPE_SPEC)
    def dispatch_attempt(self, request: Payload) -> Payload:
        ...

    @cc.read
    @cc.transfer(input=ENVELOPE_SPEC, output=ENVELOPE_SPEC)
    def query_attempt(self, request: Payload) -> Payload:
        ...

    @cc.transfer(input=ENVELOPE_SPEC, output=ENVELOPE_SPEC)
    def cancel_attempt(self, request: Payload) -> Payload:
        ...

    @cc.transfer(input=ENVELOPE_SPEC, output=ENVELOPE_SPEC)
    def send_inquiry(self, request: Payload) -> Payload:
        ...

    @cc.read
    @cc.stream
    @cc.transfer(input=ENVELOPE_SPEC, output=CHUNK_SPEC)
    def pull_archive(self, request: Payload) -> Iterator[Payload]:
        ...

    @cc.transfer(input=ENVELOPE_SPEC, output=ENVELOPE_SPEC)
    def cleanup_archive(self, request: Payload) -> Payload:
        ...

    @cc.read
    @cc.transfer(input=ENVELOPE_SPEC, output=ENVELOPE_SPEC)
    def discover_harnesses(self, request: Payload) -> Payload:
        ...

    @cc.transfer(input=ENVELOPE_SPEC, output=ENVELOPE_SPEC)
    def delete_sessions(self, request: Payload) -> Payload:
        ...

    @cc.topic
    @cc.transfer(output=HINT_SPEC)
    def node_changed(self) -> Payload:
        ...


@cc.crm(namespace="hey.my.buddy.node.exec", version=CONTRACT_VERSION)
class NodeExecutionSink:
    """Execution-process callbacks for private local IPC."""

    @cc.transfer(input=ENVELOPE_SPEC, output=ENVELOPE_SPEC)
    def submit_progress(self, request: Payload) -> Payload:
        ...

    @cc.transfer(input=ENVELOPE_SPEC, output=ENVELOPE_SPEC)
    def submit_result(self, request: Payload) -> Payload:
        ...

    @cc.transfer(input=ENVELOPE_SPEC, output=ENVELOPE_SPEC)
    def harness_prepare(self, request: Payload) -> Payload:
        ...

    @cc.read
    @cc.transfer(input=ENVELOPE_SPEC, output=ENVELOPE_SPEC)
    def cancel_state(self, request: Payload) -> Payload:
        ...

    @cc.transfer(input=ENVELOPE_SPEC, output=ENVELOPE_SPEC)
    def maintenance_answer(self, request: Payload) -> Payload:
        ...

    @cc.transfer(input=ENVELOPE_SPEC, output=ENVELOPE_SPEC)
    def profile_answer(self, request: Payload) -> Payload:
        ...
