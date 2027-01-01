"""Receipt, byte-budget and shared-log primitives of one micro task session.

The Worker role's session tools and the native drivers that verify what those
tools returned share exactly this module and nothing else (ADR-025 decision 7's
seam): the role decides what a receipt, a refusal or a pending inquiry means,
the native side independently verifies the signature, the attempt binding and
the root evidence, and both use one HMAC signing rule, one canonical JSON
encoder, one set of wire byte budgets and one shared-locked journal read. There
is deliberately no second canonical encoder, decoder, or journal reader here —
``json_codec`` and ``locking`` stay the single implementations. The finish-receipt,
tool-refusal and inquiry-receipt verification lives here;
all callers use the same rules and receive :class:`ReceiptError` on failure.
"""
from __future__ import annotations

import hashlib
import hmac
from typing import Callable

from ...json_codec import canonical_json, decode_strict_json
from ...protocol.snapshot_query import MAX_QUERY_RESULT_BYTES
from ...protocol.schemas import MAX_ANSWER_BYTES, MAX_INQUIRIES_PER_RUN as MAX_INQUIRIES, MAX_QUESTION_BYTES
from ...protocol.tool_evidence import TOOL_EVIDENCE_UNVERIFIED
from ...protocol.turn_output import MAX_OUTCOME_BYTES, TURN_OUTPUT_VERSION

#: Inquiry budgets come from the board operation contract; both native bridges
#: and their receipt verifiers consume those same values.
MAX_INQUIRY_ID_BYTES = 128

#: Honest bounds of the signed inquiry receipts the session tools return. A
#: checkpoint receipt may carry every queued question, so its budget covers
#: ``MAX_INQUIRIES`` x ``MAX_QUESTION_BYTES`` plus framing.
MAX_INQUIRY_RECEIPT_BYTES = 200 * 1024

#: The closed set of reasons a signed tool-refusal envelope may carry. Every
#: member is an expected, bounded refusal the role's tools mint for a
#: correctable caller mistake, an outstanding Host condition, or a turn that
#: already ended with an accepted finish receipt; anything else is not a
#: refusal a native verifier will recover from.
TOOL_REFUSAL_REASONS = ("invalid-arguments", "attention-outstanding", "inquiry-pending",
                        "unknown-inquiry", "inquiry-state", "inquiry-channel-absent",
                        "turn-ended")

#: A refusal detail is the same bounded correction text a plain tool error
#: carried (validator output, the pending-inquiry refusal, the attention note),
#: so it inherits the outcome byte bound; the envelope adds only fixed framing.
MAX_TOOL_REFUSAL_DETAIL_BYTES = MAX_OUTCOME_BYTES
MAX_TOOL_REFUSAL_BYTES = MAX_OUTCOME_BYTES + 4096

#: The installed native wrapper frames an MCP ``isError`` text with one bounded
#: plain header line (observed: ``MCP tool returned an error:``) before the
#: content. The verifier tolerates exactly that much transport framing when
#: dispatching to refusal verification; the framing never enters the signature,
#: and only the full HMAC over the attempt, input and tool binding decides.
MAX_TOOL_REFUSAL_PREFIX_BYTES = 256


def sign_receipt(payload: dict, key: str) -> str:
    return hmac.new(bytes.fromhex(key), canonical_json(payload).encode(), hashlib.sha256).hexdigest()


def serialized_footprint(text: str) -> int:
    """The byte length ``text`` occupies inside a canonical JSON document.

    The raw UTF-8 length cannot bound a signed envelope's wire size: JSON
    escaping costs six bytes per C0 control character (``\\u0001``), two per
    quote or backslash, while non-ASCII text stays literal under
    ``ensure_ascii=False``. Every budget that has to survive signing plus the
    native wrapper's framing is computed on this footprint, never the raw
    length.
    """
    return len(canonical_json(text).encode()) - 2


# -- the shared session-receipt verification --------------------------------------


#: Wire bound of one signed finish receipt. The role mints at
#: ``MAX_OUTCOME_BYTES``; the verifier keeps the same bounded headroom over the
#: raw payload that the refusal budget below carries, and the bound is a frame
#: limit, never a trimming instruction.
MAX_FINISH_RECEIPT_BYTES = 70000


class ReceiptError(Exception):
    """One failed shared receipt verification: a run reason code and bounded message.

    Native run loops handle this failure alongside their own native errors.
    """

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def verify_receipt(raw: object, configuration: dict,
                   validate_outcome: Callable[[object], str | None]) -> dict:
    """Verify the signed finish receipt; malformed and forged failures stay distinct.

    Every stage keeps the fatal ``invalid-finish`` code — only a fully verified
    receipt is a success — but the bounded message distinguishes an unusable
    payload (no bounded JSON, wrong object shape) from a signature, attempt-
    identity or outcome failure, without ever quoting the raw content. The
    three-field outcome rule itself belongs to the Worker role: the current
    caller injects its narrow validator, so this verification checks the
    receipt with it instead of re-deciding what a legal outcome is, and a
    role-signed receipt still never skips the signature, binding or order
    checks here.
    """
    if not isinstance(raw, str) or len(raw.encode()) > MAX_FINISH_RECEIPT_BYTES:
        raise ReceiptError("invalid-finish", "the finish tool returned no bounded JSON receipt")
    try:
        receipt = decode_strict_json(raw)
        if not isinstance(receipt, dict) or set(receipt) != {"version", "identity", "inputSha256", "outcome", "receiptId", "signature"}:
            raise ReceiptError("invalid-finish", "the finish tool receipt was not the current signed receipt object")
        signature = receipt.pop("signature")
        if not isinstance(signature, str) or not hmac.compare_digest(signature, sign_receipt(receipt, configuration["key"])):
            raise ReceiptError("invalid-finish", "the finish tool receipt failed its signature verification")
        if type(receipt["version"]) is not int or receipt["version"] != TURN_OUTPUT_VERSION:
            raise ReceiptError("invalid-finish", "the finish tool receipt version is not supported")
        if receipt["identity"] != configuration["identity"] or receipt["inputSha256"] != configuration["inputSha256"]:
            raise ReceiptError("invalid-finish", "the finish tool receipt failed its attempt-identity binding")
        if not isinstance(receipt["receiptId"], str) or len(receipt["receiptId"]) != 32 or validate_outcome(receipt["outcome"]):
            raise ReceiptError("invalid-finish", "the finish tool receipt failed its outcome validation")
        return receipt
    except ReceiptError:
        raise
    except (ValueError, TypeError, KeyError, RecursionError):
        raise ReceiptError("invalid-finish", "the finish tool receipt was malformed") from None


def _refusal_payload(raw: object) -> dict | None:
    """The candidate refusal object, tolerating only the wrapper's bounded framing.

    The installed native wrappers deliver an MCP ``isError`` text as a tool
    result prefixed with one bounded plain header line. This extracts the JSON
    candidate starting at the first ``{`` — no prose is interpreted, no
    substring is searched — and accepts it only when it decodes to a complete
    object (nothing but whitespace may follow) that explicitly claims the
    refusal format. Whether that candidate is genuine is decided solely by
    :func:`verify_tool_refusal`'s signature and binding checks.
    """
    if not isinstance(raw, str) or len(raw.encode()) > MAX_TOOL_REFUSAL_BYTES:
        return None
    text = raw.lstrip()
    start = text.find("{")
    if start < 0 or len(text[:start].encode()) > MAX_TOOL_REFUSAL_PREFIX_BYTES:
        return None
    try:
        value = decode_strict_json(text[start:])
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) and value.get("kind") == "tool-refusal" else None


def refusal_shaped(raw: object) -> bool:
    """True only when ``raw`` carries an object explicitly claiming the refusal format.

    This is dispatch between the two signed formats our own MCP emits, never
    prose recognition: a refusal-shaped payload still has to pass
    :func:`verify_tool_refusal` before anything recovers, and anything else
    keeps flowing to the (fatal) receipt verification.
    """
    return _refusal_payload(raw) is not None


def _matches_native_tool(native_tool: str, bare_tool: str, *, separator: str) -> bool:
    if separator == "__":
        return native_tool.rsplit("__", 1)[-1] == bare_tool and native_tool.endswith("__" + bare_tool)
    if separator == "_":
        suffix = "_" + bare_tool
        return (native_tool.startswith("mcp_") and not native_tool.startswith("mcp__")
                and native_tool.endswith(suffix) and not native_tool.endswith("__" + bare_tool)
                and len(native_tool) > len("mcp_") + len(suffix))
    raise ValueError(f"Unsupported MCP tool separator: {separator!r}")


def verify_tool_refusal(raw: object, configuration: dict, native_tool: str | None,
                        mounted_tools: tuple[str, ...] | list[str],
                        *, separator: str = "__") -> dict:
    """Verify one signed tool-refusal envelope against this attempt, input and tool.

    The session tools mint these for expected argument, attention and inquiry
    refusals because the native wrappers surface an MCP ``isError`` response as
    a *successful* tool result framed with a plain header; the signature binds
    the attempt identity, the turn input and the exact session tool, so a
    tampered, cross-attempt or cross-tool envelope fails here fatally instead
    of becoming a recoverable refusal. The tool binding is checked against the
    session tools this run actually mounted — never a fixed global set — so a
    refusal verifies only for the service the driver really bound. A verified
    refusal only ever means "correct the call and retry in this same native
    turn"; it can never carry an outcome or mutate state.
    """
    if separator not in ("__", "_"):
        raise ValueError(f"Unsupported MCP tool separator: {separator!r}")
    envelope = _refusal_payload(raw)
    if envelope is None or not isinstance(native_tool, str) or not native_tool:
        raise ReceiptError("invalid-tool-refusal", "the session tool returned no bounded JSON refusal envelope")
    try:
        if set(envelope) != {"version", "kind", "identity", "inputSha256",
                             "tool", "reason", "detail", "receiptId", "signature"}:
            raise ReceiptError("invalid-tool-refusal", "the tool refusal envelope was not the current signed refusal object")
        signature = envelope.pop("signature")
        if not isinstance(signature, str) or not hmac.compare_digest(signature, sign_receipt(envelope, configuration["key"])):
            raise ReceiptError("invalid-tool-refusal", "the tool refusal envelope failed its signature verification")
        if (envelope["version"] != 1 or envelope["kind"] != "tool-refusal"
                or envelope["identity"] != configuration["identity"]
                or envelope["inputSha256"] != configuration["inputSha256"]):
            raise ReceiptError("invalid-tool-refusal", "the tool refusal envelope failed its attempt-identity binding")
        if (not isinstance(envelope["tool"], str) or envelope["tool"] not in tuple(mounted_tools)
                or not _matches_native_tool(native_tool, envelope["tool"], separator=separator)):
            raise ReceiptError("invalid-tool-refusal", "the tool refusal envelope was signed for a different session tool")
        detail_usable = (isinstance(envelope["detail"], str) and bool(envelope["detail"].strip())
                         and len(envelope["detail"].encode()) <= MAX_TOOL_REFUSAL_DETAIL_BYTES
                         and "\0" not in envelope["detail"])
        if (envelope["reason"] not in TOOL_REFUSAL_REASONS
                or not isinstance(envelope["receiptId"], str) or len(envelope["receiptId"]) != 32
                or not detail_usable):
            raise ReceiptError("invalid-tool-refusal", "the tool refusal envelope failed its bounded reason validation")
        return envelope
    except ReceiptError:
        raise
    except (ValueError, TypeError, KeyError, RecursionError):
        raise ReceiptError("invalid-tool-refusal", "the tool refusal envelope was malformed") from None


def _valid_inquiry_id(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip()) and len(value.encode()) <= MAX_INQUIRY_ID_BYTES


def _valid_question_sha(value: object) -> bool:
    return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def verify_inquiry_receipt(raw: object, configuration: dict, kind: str) -> dict:
    """Verify one signed checkpoint or answer receipt from the session tools.

    The session tool only ever returns a tentative signed receipt; this is the
    controller-side authority check. The signature binds the attempt identity
    and the exact payload, so a tampered, stale or cross-attempt receipt fails
    here before any bridge state changes.
    """
    if kind not in ("inquiry-checkpoint", "inquiry-answer"):
        raise ValueError("unknown inquiry receipt kind")
    fields = ({"version", "kind", "identity", "inquiries", "receiptId", "signature"} if kind == "inquiry-checkpoint"
              else {"version", "kind", "identity", "inquiryId", "questionSha256", "answer", "receiptId", "signature"})
    #: A checkpoint receipt may name how many queued questions did not fit its
    #: serialized batch budget, so explicit batching never silently hides them.
    optional = {"morePending"} if kind == "inquiry-checkpoint" else set()
    if not isinstance(raw, str) or len(raw.encode()) > MAX_INQUIRY_RECEIPT_BYTES:
        raise ReceiptError("invalid-inquiry-receipt", f"the {kind} tool returned no bounded JSON receipt")
    try:
        receipt = decode_strict_json(raw)
        if (not isinstance(receipt, dict) or set(receipt) - optional != fields or not fields <= set(receipt)
                or ("morePending" in receipt
                    and (type(receipt["morePending"]) is not int or not 0 <= receipt["morePending"] <= MAX_INQUIRIES))):
            raise ReceiptError("invalid-inquiry-receipt", f"the {kind} receipt was not the current signed receipt object")
        signature = receipt.pop("signature")
        if not isinstance(signature, str) or not hmac.compare_digest(signature, sign_receipt(receipt, configuration["key"])):
            raise ReceiptError("invalid-inquiry-receipt", f"the {kind} receipt failed its signature verification")
        if receipt["version"] != 1 or receipt["kind"] != kind or receipt["identity"] != configuration["identity"]:
            raise ReceiptError("invalid-inquiry-receipt", f"the {kind} receipt failed its attempt-identity binding")
        if not isinstance(receipt["receiptId"], str) or len(receipt["receiptId"]) != 32:
            raise ReceiptError("invalid-inquiry-receipt", f"the {kind} receipt has no usable receipt identity")
        if kind == "inquiry-answer":
            if (not _valid_inquiry_id(receipt["inquiryId"]) or not _valid_question_sha(receipt["questionSha256"])
                    or not isinstance(receipt["answer"], str) or not receipt["answer"].strip()
                    or len(receipt["answer"].encode()) > MAX_ANSWER_BYTES):
                raise ReceiptError("invalid-inquiry-receipt", f"the {kind} receipt failed its answer binding")
        else:
            inquiries = receipt["inquiries"]
            if not isinstance(inquiries, list) or len(inquiries) > MAX_INQUIRIES:
                raise ReceiptError("invalid-inquiry-receipt", f"the {kind} receipt failed its inquiry-list binding")
            for item in inquiries:
                if (not isinstance(item, dict)
                        or set(item) - {"inquiryId", "question", "questionSha256", "state", "askedAt", "deliveredAt"}
                        or not {"inquiryId", "question", "questionSha256", "state", "askedAt"} <= set(item)
                        or not _valid_inquiry_id(item["inquiryId"]) or not _valid_question_sha(item["questionSha256"])
                        or item["state"] not in ("queued", "delivered")
                        or not isinstance(item["question"], str) or not item["question"].strip()
                        or len(item["question"].encode()) > MAX_QUESTION_BYTES
                        or not isinstance(item["askedAt"], str)
                        or not isinstance(item.get("deliveredAt", ""), str)):
                    raise ReceiptError("invalid-inquiry-receipt", f"the {kind} receipt failed its inquiry-entry binding")
        return receipt
    except ReceiptError:
        raise
    except (ValueError, TypeError, KeyError, RecursionError):
        raise ReceiptError("invalid-inquiry-receipt", f"the {kind} receipt was malformed") from None


SNAPSHOT_MCP_SERVER_NAME = "hey_my_buddy_snapshot"
MAX_SNAPSHOT_RESULT_BYTES = MAX_QUERY_RESULT_BYTES
_SNAPSHOT_ERROR_PREFIXES = ("Error: ", "MCP tool returned an error:\n")


def snapshot_digest(value: object) -> str:
    return hashlib.sha256(canonical_json(value).encode()).hexdigest()


def sign_snapshot_reply(configuration: dict, row: dict, response: dict) -> dict:
    """Sign a reply and its exact delivery claim as separate facts."""
    receipt = {
        "version": 1,
        "identity": configuration["identity"],
        "inputSha256": configuration["inputSha256"],
        "toolName": row["toolName"],
        "receiptSeq": row["receiptSeq"],
        "status": "ok" if row["ok"] else "error",
        "coverageDigest": snapshot_digest(row["coverage"]),
        "argsDigest": row["argsDigest"],
        "responseDigest": snapshot_digest(response),
    }
    return {"response": response, "receipt": {**receipt, "signature": sign_receipt(receipt, configuration["key"])}}


def _snapshot_transport(raw: object) -> tuple[str, bool | None]:
    """Unwrap only the native result forms observed for snapshot queries."""
    failed = None
    if isinstance(raw, dict):
        flags = {"success", "is_error", "isError"} & raw.keys()
        if len(flags) > 1 or any(type(raw[flag]) is not bool for flag in flags):
            raise ValueError("invalid snapshot result status")
        if "contentItems" in raw:
            items = raw["contentItems"]
            content_type = "inputText"
            failed = not raw["success"]
        elif "content" in raw:
            items = raw["content"]
            content_type = "text"
            if "is_error" in raw:
                failed = bool(raw["is_error"])
            elif "isError" in raw:
                failed = bool(raw["isError"])
            elif "success" in raw:
                failed = (not raw["success"] or isinstance(items, str)
                          and items.startswith(_SNAPSHOT_ERROR_PREFIXES[1]))
        else:
            raise ValueError("unknown snapshot result wrapper")
        if isinstance(items, list):
            if len(items) != 1 or items[0]["type"] != content_type:
                raise ValueError("expected one snapshot text result")
            raw = items[0]["text"]
        else:
            raw = items
    if not isinstance(raw, str) or len(raw.encode()) > MAX_SNAPSHOT_RESULT_BYTES + MAX_TOOL_REFUSAL_PREFIX_BYTES:
        raise ValueError("expected a bounded snapshot text result")
    for prefix in _SNAPSHOT_ERROR_PREFIXES:
        if raw.startswith(prefix):
            if failed is False:
                raise ValueError("successful snapshot wrapper carries an error prefix")
            return raw[len(prefix):], True
    return raw, failed


def snapshot_result_failed(raw: object) -> bool | None:
    """The transport's own failure conclusion for one native result form.

    The native drivers feed their observed snapshot tool result through the
    same unwrapping rule the verifier applies, so the ``ok`` fact they retain
    can never disagree with the receipt status the ledger signed. ``None``
    means the form carries no status at all; an unusable form is also ``None``
    and fails verification later on its own.
    """
    try:
        return _snapshot_transport(raw)[1]
    except (ValueError, KeyError, TypeError, IndexError):
        return None


def verify_snapshot_reply(raw: object, configuration: dict, tool_name: str, *, ok: bool) -> tuple[dict, dict]:
    """Verify one reply. The ledger verifier separately consumes its sequence."""
    try:
        text, failed = _snapshot_transport(raw)
        envelope = decode_strict_json(text)
        if set(envelope) != {"response", "receipt"}:
            raise ValueError
        receipt = dict(envelope["receipt"])
        signature = receipt.pop("signature")
        if (not isinstance(signature, str) or not hmac.compare_digest(signature, sign_receipt(receipt, configuration["key"]))
                or set(receipt) != {"version", "identity", "inputSha256", "toolName", "receiptSeq",
                                    "status", "coverageDigest", "argsDigest", "responseDigest"}
                or type(receipt["version"]) is not int or receipt["version"] != 1
                or receipt["identity"] != configuration["identity"]
                or receipt["inputSha256"] != configuration["inputSha256"]
                or receipt["toolName"] != tool_name
                or type(receipt["receiptSeq"]) is not int or receipt["receiptSeq"] < 1
                or type(ok) is not bool
                or receipt["status"] != ("ok" if ok else "error")
                or (failed is not None and failed == ok)
                or not all(_valid_question_sha(receipt[field])
                           for field in ("coverageDigest", "argsDigest", "responseDigest"))
                or receipt["responseDigest"] != snapshot_digest(envelope["response"])):
            raise ValueError
        response = envelope["response"]
        if not isinstance(response, dict) or set(response) != ({"data"} if ok else {"error"}):
            raise ValueError
        return receipt, response
    except (ValueError, KeyError, TypeError, IndexError, RecursionError):
        raise ReceiptError(TOOL_EVIDENCE_UNVERIFIED, "Snapshot reply failed its signature, status or attempt binding") from None
