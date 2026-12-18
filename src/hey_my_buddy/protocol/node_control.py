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

from ..errors import BoardError
from ..json_codec import canonical_json, decode_strict_json
from .contracts import CONTRACT_VERSION
from .harness_names import HARNESS_NAMES
from . import schemas
from .stop import TERMINATION_REASONS
from .schemas import INQUIRY_ID_PATTERN, MAX_QUESTION_BYTES, SHA256_PATTERN


MAX_CONTROL_BYTES = 1024 * 1024
MAX_PAIRING_BYTES = 8192
MAX_CHUNK_BYTES = 1024 * 1024
MAX_SNAPSHOT_BYTES = 8 * 1024 * 1024
MAX_INPUT_BYTES = 1024**4
CALL_ID_PATTERN = r"^[A-Za-z0-9_-]{1,128}$"
CALL_ID_SEPARATOR = "_"
BOARD_ID_METADATA = "board-id"
NODE_ID_METADATA = "node-id"
INPUT_BINDING_METADATA = "input-binding"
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
_ARCHIVE_KIND = ("normal", "interrupted")
_STOP = {"reason": "text", "force": "bool", "graceSeconds": "seconds",
         "stopInitiator": "text", "stopPurpose": "text"}
_PROGRESS = {
    "identityConfirmed": "bool", "liveEndpoint": "text",
    "waitingReason": "text", "waitingHintSeq": "u32",
    "phase": "text", "message": "text",
}
_INPUT = {"sha256": "sha256", "sizeBytes": "inputBytes"}
_LAUNCH = {"command": ["argument"], "startupFile": _FILE, "executionInput": _record(_INPUT), "cwd": "text",
           "budgetSeconds": "seconds", "graceSeconds": "seconds", "envFile": _FILE}
_ARCHIVE_REQUEST = _record({**_ATTEMPT, "archiveSha256": "sha256"})
_PRIVATE_ROOT = _record({"harness": tuple(sorted(HARNESS_NAMES)), "taskId": "uuid"})
_SESSION_RECORD = _record({"group": "sessionGroup", "attemptId": "uuid"})
GIT_OBJECT_PATTERN = r"[0-9a-f]{40}(?:[0-9a-f]{24})?"
SESSION_GROUP_PATTERN = rf"(?:macro-[A-Za-z0-9-]{{1,120}}|run:{UUID_PATTERN})"
_ID_PATTERNS = {"uuid": UUID_PATTERN, "sha256": SHA256_PATTERN, "inquiryId": INQUIRY_ID_PATTERN,
                "hex64": SHA256_PATTERN, "sas": r"[0-9]{6}",
                "commit": GIT_OBJECT_PATTERN,
                "workspace": r"ws-[0-9a-f]{32}", "sessionGroup": SESSION_GROUP_PATTERN}
_CATALOG_SNAPSHOT_SCHEMA = _record({
    "catalogDigest": "sha256", "harnesses": ["object"], "catalogCurrent": ["object"],
    "modelServices": ["object"], "buddies": ["object"],
})
_BUDDY_ENABLE_CHANGES = [_record({
    "harness": "text", "provider": "text", "model": "text", "effort": "text", "enabled": "bool",
})]
_INQUIRY_FACT = _record({"questionSha256": "sha256",
                         "state": ("queued", "claimed", "delivered", "answered", "discarded", "unavailable"),
                         "delivery": "nullableObject", "answer": "nullableObject"})

# JSON fields at the request and response boundary. A None side has no
# envelope because it is a stream item, a topic delivery or no input.
NODE_FACT_SCHEMAS = {
    "node_info": {
        "request": _record(_NODE),
        "response": _record({**_NODE, "nodeBoardId": "uuid", "nodeName": "text", "capacity": "nonnegative", "ledgerId": "uuid"},
                            {"runtimeIdentity": "text", "runtime": "text", "pid": "positive", "activeCount": "nonnegative",
                             "platform": "text", "arch": "text", "catalogDigest": "sha256"}),
    },
    "dispatch_attempt": {
        "request": _record({**_ATTEMPT, "requestSha256": "sha256", "ledgerId": "uuid"}, _LAUNCH),
        "response": _record({**_ATTEMPT, "requestSha256": "sha256", "status": "text"},
                            {**_ARCHIVE, "archiveKind": _ARCHIVE_KIND, "errorCode": "text", "retryAfterMs": "nonnegative",
                             "stopped": "bool", "stopReason": "text"}),
    },
    "query_attempt": {
        "request": _record(_ATTEMPT),
        "response": _record(
            {**_ATTEMPT, "status": "text", "stopped": "bool", "ledgerId": "uuid"},
            {**_ARCHIVE, **_PROGRESS, "archiveKind": _ARCHIVE_KIND, "requestSha256": "sha256", "stopReason": "text",
             "processIdentity": "object", "progress": "object", "probeUnknown": "bool", "harnessProbeUnknown": "bool",
             "cancelRequested": "bool", "stopInitiator": "text", "terminationReason": "text",
             "force": "bool", "exitCode": "integer"},
        ),
    },
    "cancel_attempt": {
        "request": _record({**_ATTEMPT, "ledgerId": "uuid"}, _STOP),
        "response": _record({"accepted": "bool", "ledgerId": "uuid"}, {"status": "text", "stopped": "bool",
                                                   "stopReason": "text", "tombstoned": "bool"}),
    },
    "send_inquiry": {
        "request": _record(_ATTEMPT, {"mode": ("observe", "question"), "inquiryId": "inquiryId",
                                     "question": "question", "timeoutMs": "inquiryMs",
                                     "waitMs": "waitMs", "observeLimit": "observeLimit", "fields": ["text"]}),
        "response": _record({"accepted": "bool"}, {"result": "object", "inquiry": _INQUIRY_FACT}),
    },
    "pull_archive": {"request": _ARCHIVE_REQUEST, "response": None},
    "cleanup_archive": {
        "request": _record(_ATTEMPT, {"archiveSha256": "sha256"}),
        "response": _record({"accepted": "bool"}, {"status": "text", "alreadyCleaned": "bool"}),
    },
    "get_catalog_snapshot": {
        "request": _record(_NODE),
        "response": None,
        "streamResult": _CATALOG_SNAPSHOT_SCHEMA,
    },
    "refresh_harnesses": {
        "request": _record(_NODE, {"harness": "text", "harnesses": ["text"]}),
        "response": None,
        "streamResult": _CATALOG_SNAPSHOT_SCHEMA,
    },
    "set_local_buddy_enabled": {
        "request": _record(_NODE, {"changes": _BUDDY_ENABLE_CHANGES,
                                   "buddies": _BUDDY_ENABLE_CHANGES,
                                   "buddySettings": _BUDDY_ENABLE_CHANGES}),
        "response": _record({
            "results": _BUDDY_ENABLE_CHANGES,
            "catalogDigest": "sha256",
        }),
    },
    "repo_refs": {
        "request": _record({**_NODE, "projectId": "sha256"}),
        "response": _record({"commits": ["commit"]}),
    },
    "cleanup_workspace": {
        "request": _record({**_NODE, "workspaceId": "workspace"}),
        "response": _record({"accepted": "bool", "cleaned": "bool"}),
    },
    "pull_input": {
        "request": _record({**_ATTEMPT, **_INPUT}),
        "response": None,
    },
    "delete_sessions": {
        "request": _record({**_NODE, "sessions": [_SESSION]},
                           {"privateRoots": [_PRIVATE_ROOT], "sessionRecords": [_SESSION_RECORD],
                            "attemptTasks": ["uuid"]}),
        "response": _record({"deleted": [_SESSION]}),
    },
    "node_changed": {"request": None, "response": None},
    "submit_progress": {
        "request": _record(_ATTEMPT, {**_PROGRESS, "processIdentity": _FILE, "progress": _FILE}),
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
    elif rule in ("positive", "nonnegative", "integer", "u32", "waitMs", "inquiryMs", "observeLimit", "inputBytes"):
        minimum = {"positive": 1, "integer": -MAX_I64 - 1, "inquiryMs": 100, "observeLimit": 1,
                   "inputBytes": 1}.get(rule, 0)
        maximum = {"u32": 2**32 - 1, "waitMs": MAX_WAIT_MS, "inquiryMs": 5000, "observeLimit": 256,
                   "inputBytes": MAX_INPUT_BYTES}.get(rule, MAX_I64)
        valid = type(value) is int and minimum <= value <= maximum
    elif rule == "seconds":
        valid = type(value) in (int, float) and 0 <= value <= MAX_SECONDS and math.isfinite(value)
    elif rule == "bool":
        valid = type(value) is bool
    elif rule == "object":
        valid = isinstance(value, dict)
    elif rule in ("harnessHealth", "nullableObject"):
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
    if method == "refresh_harnesses" and "harness" in fact and "harnesses" in fact:
        raise ValueError("refresh_harnesses accepts harness or harnesses, not both")
    if method == "set_local_buddy_enabled":
        present = [key for key in ("changes", "buddies", "buddySettings") if key in fact]
        if len(present) != 1:
            raise ValueError("set_local_buddy_enabled requires exactly one of changes, buddies or buddySettings")
    return fact


def validate_input_binding(fact: dict, *, board_id: str, node_id: str) -> None:
    _validate_record(fact, NODE_FACT_SCHEMAS["pull_input"]["request"], "pull_input.request")
    if (fact["boardId"], fact["nodeId"]) != (board_id, node_id):
        raise ValueError("input binding does not belong to the authenticated board and node")


def remote_discovery_view(record: dict, *, redactor=None) -> dict:
    """Project discovery onto the operational facts a remote Board can receive."""
    from .remote_redaction import RemotePathRedactor, redact_remote_reason

    if redactor is None:
        redactor = RemotePathRedactor()
        redactor.add_discovery(record)

    def project(item, fields):
        view = {field: item[field] for field in fields if field in item}
        if "reason" in view:
            view["reason"] = redact_remote_reason(view["reason"], redactor=redactor)
        return view

    fields = ("harness", "status", "available", "version", "source", "permissions",
              "permissionsVerifiedVersion", "account", "billingByProvider", "reason")
    view = project(record, fields)
    if (failure := record.get("accountReadFailure")) is not None:
        view["accountReadFailure"] = project(failure, ("reason", "errorType", "diagnosticCode", "observedAt", "status"))

    def candidates(items):
        return [project(item, ("source", "status", "reason")) for item in items]

    if record.get("candidates") is not None:
        view["candidates"] = candidates(record["candidates"])
    if (probe := record.get("lastProbe")) is not None:
        view["lastProbe"] = project(probe, ("status", "reason", "observedAt", "diagnosticCode"))
        if probe.get("candidates") is not None:
            view["lastProbe"]["candidates"] = candidates(probe["candidates"])
    return redactor.redact_value(view)


_SYNC_HEALTH_EXCLUDED_KEYS = frozenset({
    "manualPath", "locationFingerprint", "fingerprint", "scanFingerprint", "executable", "command",
    "observedAt", "checkedAt", "expiresAt", "scanAfter", "updatedAt", "readAt", "updated_at", "read_at",
})
_SYNC_HEALTH_FIELDS = frozenset({
    "harness", "status", "available", "version", "source", "permissions", "permissionsVerifiedVersion",
    "account", "billingByProvider", "reason", "accountReadFailure", "candidates", "lastProbe",
})
_CATALOG_CURRENT_FIELDS = frozenset({"harness", "status", "accountStatus", "reason", "content"})
_MODEL_SERVICE_FIELDS = frozenset({
    "harness", "provider", "model", "description", "contextWindow", "inputModalities",
    "unavailable", "unavailableContent", "pendingSince", "confirmedAbsentAt",
})
_BUDDY_SYNC_FIELDS = frozenset({
    "harness", "provider", "model", "effort", "effortRank", "retired", "enabled",
})


def _strip_sync_health(value):
    if isinstance(value, dict):
        return {key: _strip_sync_health(item) for key, item in value.items()
                if key not in _SYNC_HEALTH_EXCLUDED_KEYS}
    if isinstance(value, list):
        return [_strip_sync_health(item) for item in value]
    return value


def canonical_catalog_facts(facts: dict) -> dict:
    """The canonical syncable catalog facts over which catalogDigest is defined."""
    return {
        "harnesses": sorted((_strip_sync_health(item) for item in facts["harnesses"]),
                            key=lambda item: item.get("harness", "")),
        "catalogCurrent": sorted(
            ({key: item[key] for key in _CATALOG_CURRENT_FIELDS} for item in facts["catalogCurrent"]),
            key=lambda item: item["harness"]),
        "modelServices": sorted(
            ({key: item[key] for key in _MODEL_SERVICE_FIELDS} for item in facts["modelServices"]),
            key=lambda item: (item["harness"], item["provider"], item["model"])),
        "buddies": sorted(
            ({key: item[key] for key in _BUDDY_SYNC_FIELDS} for item in facts["buddies"]),
            key=lambda item: (item["harness"], item["provider"], item["model"], item["effort"])),
    }


def catalog_snapshot_digest(facts: dict) -> str:
    return hashlib.sha256(canonical_json(canonical_catalog_facts(facts)).encode("utf-8")).hexdigest()


def _snapshot_text(value, field, *, nullable=False, allow_empty=True):
    if value is None and nullable:
        return
    if not isinstance(value, str) or "\0" in value or (not allow_empty and not value):
        raise ValueError(f"invalid catalog snapshot {field}")
    _bounded_size(len(value.encode("utf-8")), MAX_TEXT_BYTES, field)


def validate_catalog_snapshot(fact: dict) -> dict:
    """Validate a catalog snapshot at the node/board boundary and check its digest."""
    _validate_record(fact, _CATALOG_SNAPSHOT_SCHEMA, "catalog_snapshot")
    seen_harnesses = set()
    for item in fact["harnesses"]:
        if not isinstance(item, dict) or not item.keys() <= _SYNC_HEALTH_FIELDS:
            raise ValueError("invalid catalog snapshot harness health")
        if not isinstance(item.get("harness"), str) or not item["harness"] or item["harness"] in seen_harnesses:
            raise ValueError("invalid catalog snapshot harness name")
        if not isinstance(item.get("status"), str) or not item["status"]:
            raise ValueError("invalid catalog snapshot harness status")
        if any(key in item for key in _SYNC_HEALTH_EXCLUDED_KEYS):
            raise ValueError("catalog snapshot harness health carries a local-only field")
        seen_harnesses.add(item["harness"])
    seen_current = set()
    for item in fact["catalogCurrent"]:
        if not isinstance(item, dict) or set(item) != _CATALOG_CURRENT_FIELDS:
            raise ValueError("invalid catalog snapshot catalog_current entry")
        for field in ("harness", "status", "accountStatus"):
            if not isinstance(item[field], str) or not item[field]:
                raise ValueError(f"invalid catalog snapshot catalog_current {field}")
        if item["harness"] in seen_current:
            raise ValueError("repeated catalog snapshot catalog_current harness")
        if item["reason"] is not None and not isinstance(item["reason"], dict):
            raise ValueError("invalid catalog snapshot catalog_current reason")
        _snapshot_text(item["content"], "content", nullable=True)
        seen_current.add(item["harness"])
    seen_models = set()
    for item in fact["modelServices"]:
        if not isinstance(item, dict) or set(item) != _MODEL_SERVICE_FIELDS:
            raise ValueError("invalid catalog snapshot model_services entry")
        identity = tuple(item[key] for key in ("harness", "provider", "model"))
        if any(not isinstance(value, str) or not value for value in identity) or identity in seen_models:
            raise ValueError("invalid catalog snapshot model service identity")
        seen_models.add(identity)
        _snapshot_text(item["description"], "description")
        if item["contextWindow"] is not None and (
                type(item["contextWindow"]) is not int or item["contextWindow"] <= 0):
            raise ValueError("invalid catalog snapshot contextWindow")
        modalities = item["inputModalities"]
        if not isinstance(modalities, list) or any(not isinstance(value, str) for value in modalities):
            raise ValueError("invalid catalog snapshot inputModalities")
        if item["unavailable"] is not None and (
                not isinstance(item["unavailable"], dict)
                or set(item["unavailable"]) != {"code", "params"}
                or not isinstance(item["unavailable"]["code"], str)
                or not isinstance(item["unavailable"]["params"], dict)):
            raise ValueError("invalid catalog snapshot unavailable reason")
        _snapshot_text(item["unavailableContent"], "unavailableContent", nullable=True)
        _snapshot_text(item["pendingSince"], "pendingSince", nullable=True, allow_empty=False)
        _snapshot_text(item["confirmedAbsentAt"], "confirmedAbsentAt", nullable=True, allow_empty=False)
    seen_buddies = set()
    for item in fact["buddies"]:
        if not isinstance(item, dict) or set(item) != _BUDDY_SYNC_FIELDS:
            raise ValueError("invalid catalog snapshot buddy entry")
        identity = tuple(item[key] for key in ("harness", "provider", "model", "effort"))
        if any(not isinstance(value, str) or not value for value in identity) or identity in seen_buddies:
            raise ValueError("invalid catalog snapshot buddy identity")
        seen_buddies.add(identity)
        if type(item["effortRank"]) is not int or item["effortRank"] < 0:
            raise ValueError("invalid catalog snapshot effortRank")
        if type(item["retired"]) is not bool or type(item["enabled"]) is not bool:
            raise ValueError("invalid catalog snapshot buddy flags")
    if fact["catalogDigest"] != catalog_snapshot_digest(fact):
        raise ValueError("catalogDigest does not match the catalog snapshot facts")
    return fact


def decode_catalog_snapshot(raw: bytes) -> dict:
    _bounded_size(len(raw), MAX_SNAPSHOT_BYTES, "catalog snapshot stream")
    fact = decode_strict_json(raw)
    return validate_catalog_snapshot(fact)


def validate_launch(fact: dict) -> None:
    if "executionInput" in fact:
        if fact.keys() & {"command", "cwd", "startupFile", "envFile", "budgetSeconds"}:
            raise ValueError("execution input carries its own launch material")
        if fact["requestSha256"] != dispatch_request_digest(fact):
            raise ValueError("execution input does not bind the dispatch digest")
    elif "command" in fact:
        if not fact["command"] or not fact["command"][0]:
            raise ValueError("command must start with an executable")
    elif "startupFile" not in fact and "executionInput" not in fact:
        raise ValueError("dispatch requires launch material")


def dispatch_request_digest(fact) -> str:
    immutable = {name: value for name, value in fact.items() if name not in {"requestSha256", "ledgerId"}}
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


_PAIR_IDENTITY = {"nodeId": "uuid", "nodeName": "text", "boardId": "uuid",
                  "platform": "text", "arch": "text", "contractVersion": "text", "relayRoute": "text"}
_PAIR_CREDENTIAL = {"token": "hex64", "ledgerId": "uuid", "relayRoute": "text",
                    "nodeBoardId": "uuid", "nodeName": "text", "platform": "text", "arch": "text"}
PAIRING_FACT_SCHEMAS = {
    "preview": {
        "request": _record({}), "response": _record(_PAIR_IDENTITY),
    },
    "request_pair": {
        "request": _record({"requestId": "uuid", "challengeHash": "sha256",
                            "initiatorNodeId": "uuid", "initiatorBoardId": "uuid",
                            "initiatorNodeName": "text", "initiatorPlatform": "text",
                            "initiatorArch": "text", "bidirectional": "bool",
                            "contractVersion": "text"}),
        "response": _record({"status": ("pending", "approved", "rejected", "expired")}),
    },
    "poll_pair": {
        "request": _record({"requestId": "uuid", "challengeHash": "sha256"}),
        "response": _record({"status": ("pending", "approved", "rejected", "expired")}),
    },
    "complete_pair": {
        "request": _record({"requestId": "uuid", "challengeSecret": "hex64"},
                           {"reverseToken": "hex64", "reverseRelayRoute": "text", "reverseInputRoute": "text"}),
        "response": _record(_PAIR_CREDENTIAL),
    },
    "claim_invite": {
        "request": _record({"inviteId": "uuid", "inviteSecret": "hex64",
                            "initiatorNodeId": "uuid", "initiatorBoardId": "uuid",
                            "initiatorNodeName": "text", "initiatorPlatform": "text",
                            "initiatorArch": "text", "bidirectional": "bool",
                            "contractVersion": "text"},
                           {"reverseToken": "hex64", "reverseRelayRoute": "text", "reverseInputRoute": "text"}),
        "response": _record(_PAIR_CREDENTIAL),
    },
}


def decode_pairing_fact(method: str, direction: str, payload: Payload) -> dict:
    """Validate the isolated unauthenticated CRM before it reaches pairing state."""
    if method not in PAIRING_FACT_SCHEMAS or direction not in ("request", "response"):
        raise ValueError("unknown pairing fact")
    fact = decode_envelope(payload)
    _bounded_size(len(canonical_json(fact).encode("utf-8")), MAX_PAIRING_BYTES, "pairing fact")
    if direction == "response" and set(fact) == {"error"}:
        error = fact["error"]
        if (not isinstance(error, dict) or set(error) != {"code", "message"}
                or not all(isinstance(value, str) and 0 < len(value) <= 256 for value in error.values())):
            raise ValueError("invalid pairing error")
        raise BoardError(error["code"], error["message"])
    _validate_record(fact, PAIRING_FACT_SCHEMAS[method][direction], f"pairing.{method}.{direction}")
    if method in ("complete_pair", "claim_invite") and direction == "request":
        reverse = {"reverseToken", "reverseRelayRoute", "reverseInputRoute"}
        present = reverse & fact.keys()
        if present and present != reverse:
            raise ValueError("reciprocal credential is incomplete")
        if method == "claim_invite" and bool(present) != fact["bidirectional"]:
            raise ValueError("reciprocal credential must match pairing direction")
    return fact


def decode_sink_response(method: str, payload: Payload) -> dict:
    fact = decode_envelope(payload)
    if set(fact) == {"error"}:
        error = fact["error"]
        raise BoardError(error["code"], error["message"], **error.get("details", {}))
    _validate_record(fact, NODE_FACT_SCHEMAS[method]["response"], f"{method}.response")
    return fact


def validate_execution_report(params: dict, *, interrupted=False) -> None:
    """Validate the other process's report shape at the receipt boundary."""
    schemas.reject_unknown(
        params,
        {
            "status",
            "result",
            "error",
            "exitCode",
            "signal",
            "shutdownConfirmed",
            "artifacts",
            "runtimeIdentity",
            "elapsedSeconds",
            "logPaths",
            "terminationReason",
        },
        "execution.result",
    )
    status = schemas.required_string(params, "status", max_length=32)
    if status not in ("ok", "failed", "cancelled"):
        raise BoardError("INVALID_ARGUMENT", "status must be 'ok', 'failed' or 'cancelled'")
    result = params.get("result")
    if result is not None and not isinstance(result, dict):
        raise BoardError("INVALID_ARGUMENT", "result must be an object when provided")
    artifacts = params.get("artifacts", [])
    if not isinstance(artifacts, list) or len(artifacts) > 100:
        raise BoardError("INVALID_ARGUMENT", "artifacts must be a list of at most 100 entries")
    for artifact in artifacts:
        if not isinstance(artifact, dict):
            raise BoardError("INVALID_ARGUMENT", "Each artifact must be an object")
        schemas.required_string(artifact, "location", max_length=4096)
    shutdown_confirmed = schemas.optional_bool(params, "shutdownConfirmed", False)
    exit_code = params.get("exitCode")
    if exit_code is not None and (isinstance(exit_code, bool) or not isinstance(exit_code, int)):
        raise BoardError("INVALID_ARGUMENT", "exitCode must be an integer or null")
    schemas.optional_string(params, "signal", max_length=32)
    # A supplied termination classification must be one of the declared reasons: a completion that beat a cancellation is
    # recorded as completed rather than re-labelled by the losing race.
    termination_reason = schemas.optional_string(params, "terminationReason", max_length=32)
    if termination_reason is not None and termination_reason not in TERMINATION_REASONS:
        raise BoardError(
            "INVALID_ARGUMENT",
            f"terminationReason must be one of {', '.join(TERMINATION_REASONS)}",
            field="terminationReason",
        )
    if termination_reason == "interrupted" and (not interrupted or status != "failed"):
        raise BoardError("INVALID_ARGUMENT", "An interrupted failure requires an interrupted node archive",
                         field="terminationReason")
    stop_reasons = {"pause", "wrap-up", "grace-expired", "forced-stop", "console-stop", "service-stop",
                    "unknown-stop", "node-owner-stop"}
    if termination_reason in stop_reasons and not shutdown_confirmed:
        raise BoardError("INVALID_ARGUMENT", "A stop termination reason requires confirmed shutdown",
                         field="terminationReason")
    if termination_reason in ("pause", "wrap-up", "node-owner-stop") and status != "cancelled":
        raise BoardError("INVALID_ARGUMENT", "pause, wrap-up and node-owner-stop require a cancelled result",
                         field="terminationReason")
    schemas.optional_string(params, "error", max_length=4000)
    schemas.optional_string(params, "runtimeIdentity")
    log_paths = params.get("logPaths")
    if log_paths is not None and (not isinstance(log_paths, dict) or any(
            not isinstance(path, str) or not path or len(path) > 4096 or "\0" in path for path in log_paths.values())):
        raise BoardError("INVALID_ARGUMENT", "logPaths must be an object of bounded path strings")
    elapsed = params.get("elapsedSeconds")
    if elapsed is not None and (isinstance(elapsed, bool) or not isinstance(elapsed, (int, float))):
        raise BoardError("INVALID_ARGUMENT", "elapsedSeconds must be a number when provided")

@cc.crm(namespace="hey.my.buddy.node.pairing", version=CONTRACT_VERSION)
class NodePairing:
    """Bounded unauthenticated pairing traffic on an isolated c4 route."""

    @cc.read
    @cc.transfer(input=ENVELOPE_SPEC, output=ENVELOPE_SPEC)
    def preview(self, request: Payload) -> Payload:
        ...

    @cc.transfer(input=ENVELOPE_SPEC, output=ENVELOPE_SPEC)
    def request_pair(self, request: Payload) -> Payload:
        ...

    @cc.read
    @cc.transfer(input=ENVELOPE_SPEC, output=ENVELOPE_SPEC)
    def poll_pair(self, request: Payload) -> Payload:
        ...

    @cc.transfer(input=ENVELOPE_SPEC, output=ENVELOPE_SPEC)
    def complete_pair(self, request: Payload) -> Payload:
        ...

    @cc.transfer(input=ENVELOPE_SPEC, output=ENVELOPE_SPEC)
    def claim_invite(self, request: Payload) -> Payload:
        ...


@cc.crm(namespace="hey.my.buddy.node", version=CONTRACT_VERSION)
class NodeControl:
    """Board-to-node operations over local IPC or the isolated node relay."""

    @cc.read
    @cc.transfer(input=ENVELOPE_SPEC, output=ENVELOPE_SPEC)
    def node_info(self, request: Payload) -> Payload:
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
    @cc.stream
    @cc.transfer(input=ENVELOPE_SPEC, output=CHUNK_SPEC)
    def get_catalog_snapshot(self, request: Payload) -> Iterator[Payload]:
        ...

    @cc.stream
    @cc.transfer(input=ENVELOPE_SPEC, output=CHUNK_SPEC)
    def refresh_harnesses(self, request: Payload) -> Iterator[Payload]:
        ...

    @cc.transfer(input=ENVELOPE_SPEC, output=ENVELOPE_SPEC)
    def set_local_buddy_enabled(self, request: Payload) -> Payload:
        ...

    @cc.read
    @cc.transfer(input=ENVELOPE_SPEC, output=ENVELOPE_SPEC)
    def repo_refs(self, request: Payload) -> Payload:
        ...

    @cc.transfer(input=ENVELOPE_SPEC, output=ENVELOPE_SPEC)
    def cleanup_workspace(self, request: Payload) -> Payload:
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


@cc.crm(namespace="hey.my.buddy.board.input", version=CONTRACT_VERSION)
class BoardInput:
    """Attempt-bound reverse stream on a runtime dedicated to input delivery."""

    @cc.read
    @cc.stream
    @cc.transfer(input=ENVELOPE_SPEC, output=CHUNK_SPEC)
    def pull_input(self, request: Payload) -> Iterator[Payload]:
        ...
