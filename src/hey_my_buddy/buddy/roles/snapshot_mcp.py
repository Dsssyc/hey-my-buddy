"""Attempt-local frozen snapshot service for stdio MCP and direct queries."""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import sys

from ... import locking, private_dirs
from ...errors import BoardError
from ...json_codec import canonical_json, decode_strict_json
from ...private_files import publish_bytes, read_snapshot, read_text
from ...protocol import router_selection
from ...protocol.router_selection import SUBMIT_DECISION
from ...protocol.snapshot_query import QueryError, SnapshotQuery
from ...protocol.tool_evidence import TOOL_EVIDENCE_UNVERIFIED
from ..harnesses.run_contract import RunValue
from ..harnesses.session_receipts import (
    MAX_SNAPSHOT_RESULT_BYTES,
    SNAPSHOT_MCP_SERVER_NAME,
    ReceiptError,
    sign_snapshot_reply,
    snapshot_digest,
    verify_snapshot_reply,
)

MCP_READY_NAME = "mcp-ready.json"
_LEDGER_NAME = "snapshot-queries.jsonl"
_MCP_PREFIX = f"mcp__{SNAPSHOT_MCP_SERVER_NAME}__"
_MAX_REQUEST_BYTES = 512 * 1024
_MAX_LEDGER_ROW_BYTES = 64 * 1024
MAX_SUBMIT_ATTEMPTS = 4
_SUBMIT_LOCK_CODES = frozenset({"decision-already-accepted", "submit-retries-exhausted"})
_RPC_HEADER_BYTES = 256


def _call_key(identity: dict, call_id: str) -> tuple[str, str]:
    if not isinstance(identity, dict) or not identity or not isinstance(call_id, str) or not call_id:
        raise ValueError("Snapshot call requires a native root identity and call ID")
    return canonical_json(identity), call_id


def _result(envelope: dict, *, ok: bool, direct: bool = False) -> dict:
    text = canonical_json(envelope)
    if direct:
        return {"success": ok, "contentItems": [{"type": "inputText", "text": text}]}
    return {"content": [{"type": "text", "text": text}], "isError": not ok}


@dataclass(frozen=True)
class VerifiedSnapshotCalls:
    keys: frozenset[tuple[str, str]]
    coverage: list[dict]
    submission: RunValue | None


def _append_row(stream, row: dict) -> None:
    encoded = canonical_json(row).encode() + b"\n"
    if len(encoded) > _MAX_LEDGER_ROW_BYTES:
        raise ValueError("Snapshot query ledger row exceeded its byte limit")
    stream.write(encoded)
    stream.flush()
    os.fsync(stream.fileno())


def _read_rows(stream) -> dict:
    stream.seek(0)
    rows = {}
    while line := stream.readline(_MAX_LEDGER_ROW_BYTES + 1):
        if len(line) > _MAX_LEDGER_ROW_BYTES or not line.endswith(b"\n"):
            raise ValueError("Invalid snapshot query ledger frame")
        row = decode_strict_json(line)
        sequence = row["receiptSeq"]
        if type(sequence) is not int or sequence != len(rows) + 1:
            raise ValueError("Invalid snapshot query ledger sequence")
        rows[sequence] = row
    return rows


class SnapshotService:
    """The only writer of this attempt's signed delivery ledger."""

    def __init__(self, document: dict, invocation_root: Path, configuration: dict, *, plane: str = "routing"):
        self.document = document
        self.query = SnapshotQuery(document, plane=plane)
        self.configuration = configuration
        # A new attempt receives a new invocation root and a new HMAC key.
        self.ledger = private_dirs.ensure_private_dir(invocation_root) / _LEDGER_NAME
        self.tools = self.query.tools()
        if plane == "routing":
            exploration = (document.get("exploration") or {}).get("quota") is True
            self.tools.append({
                "name": SUBMIT_DECISION,
                "description": (
                    "Submit the final Router decision. Use null buddyId to abstain. "
                    f"Use at most {router_selection.MAX_NOTE} characters and "
                    f"{router_selection.MAX_NOTE_BYTES} UTF-8 bytes in note, and at most "
                    f"{router_selection.MAX_REFERENCES} evidence entries. Each ref can contain at most "
                    f"{router_selection.MAX_REF} characters and {router_selection.MAX_REF_BYTES} UTF-8 bytes. "
                    "Correct a rejected submission while retries remain. After acceptance, end the turn immediately."
                ),
                "inputSchema": router_selection.submit_decision_schema(document["routingMode"], exploration=exploration),
            })
        self.tool_names = {tool["name"] for tool in self.tools}

    @classmethod
    def from_file(cls, config_path: Path):
        configuration = decode_strict_json(read_text(config_path))
        source = configuration["snapshot"]
        document = read_snapshot(Path(source["stateDir"]), source["namespace"], source["owner"],
                                 source["reference"], round=source.get("round"))
        return cls(document, config_path.parent, configuration, plane=source["namespace"])

    def _last_sequence(self, stream) -> int:
        size = stream.seek(0, os.SEEK_END)
        if not size:
            return 0
        # A ledger row is bounded by the page that delivered its coverage.
        stream.seek(max(0, size - _MAX_LEDGER_ROW_BYTES))
        tail = stream.read()
        if not tail.endswith(b"\n"):
            raise ValueError("Incomplete snapshot query ledger row")
        return decode_strict_json(tail.rstrip(b"\n").rsplit(b"\n", 1)[-1])["receiptSeq"]

    def call(self, tool_name: str, args: object, *, native_identity: dict | None = None,
             call_id: str | None = None) -> tuple[dict, bool]:
        """Issue one signed result. Direct callers supply their native call key."""
        if tool_name not in self.tool_names:
            raise QueryError("Unknown snapshot query tool")
        key = None
        if native_identity is not None or call_id is not None:
            key = _call_key(native_identity, call_id)
        args_digest = snapshot_digest(args)
        direct = key is not None
        byte_limit = MAX_SNAPSHOT_RESULT_BYTES - (0 if direct else _RPC_HEADER_BYTES)

        if tool_name == SUBMIT_DECISION:
            return self._submit_decision(args, args_digest, key, byte_limit)

        def fits(data: dict, coverage: dict) -> bool:
            effective = {} if data.get("items") == [] or data.get("text") == "" else coverage
            preview_row = {"receiptSeq": 9_999_999_999, "toolName": tool_name, "argsDigest": args_digest,
                           "ok": True, "coverage": effective,
                           "directCall": list(key) if key is not None else None}
            preview = sign_snapshot_reply(self.configuration, preview_row, {"data": data})
            return len(canonical_json(_result(preview, ok=True, direct=direct)).encode("utf-8")) <= byte_limit

        try:
            data, coverage = self.query.call(tool_name, args, fits=fits)
            response, ok = {"data": data}, True
        except QueryError as error:
            response, ok, coverage = {"error": str(error)[:256]}, False, {}
        fd = private_dirs.open_regular_fd(self.ledger, os.O_RDWR | os.O_CREAT | os.O_APPEND)
        with os.fdopen(fd, "a+b") as stream:
            locking.lock(stream.fileno())
            row = {"receiptSeq": self._last_sequence(stream) + 1, "toolName": tool_name,
                   "argsDigest": args_digest, "ok": ok, "coverage": coverage,
                   "directCall": list(key) if key is not None else None}
            if ok:
                # An empty page is an attributed call without a delivery claim.
                payload = response["data"]
                if payload.get("items") == [] or payload.get("text") == "":
                    row["coverage"] = {}
            envelope = sign_snapshot_reply(self.configuration, row, response)
            if len(canonical_json(_result(envelope, ok=ok, direct=direct)).encode()) > byte_limit:
                row.update(ok=False, coverage={})
                ok = False
                envelope = sign_snapshot_reply(self.configuration, row, {"error": "Snapshot result exceeded its byte limit"})
                if len(canonical_json(_result(envelope, ok=False, direct=direct)).encode()) > byte_limit:
                    raise ValueError("Snapshot receipt configuration exceeded its byte limit")
            _append_row(stream, row)
        return envelope, ok

    def _submit_decision(self, args, args_digest, key, byte_limit) -> tuple[dict, bool]:
        fd = private_dirs.open_regular_fd(self.ledger, os.O_RDWR | os.O_CREAT | os.O_APPEND)
        with os.fdopen(fd, "a+b") as stream:
            locking.lock(stream.fileno())
            rows = _read_rows(stream)
            submits = [row for row in rows.values() if row["toolName"] == SUBMIT_DECISION]
            rejected = sum(row["ok"] is False and row["errorCode"] not in _SUBMIT_LOCK_CODES
                           for row in submits)
            row = {"receiptSeq": len(rows) + 1, "toolName": SUBMIT_DECISION, "argsDigest": args_digest,
                   "ok": False, "coverage": {}, "directCall": list(key) if key is not None else None}
            if any(previous["ok"] is True for previous in submits):
                error = {"code": "decision-already-accepted", "remainingRetries": 0,
                         "message": "The decision was already accepted. End the turn now."}
            elif rejected >= MAX_SUBMIT_ATTEMPTS:
                error = {"code": "submit-retries-exhausted", "remainingRetries": 0,
                         "message": "No submission retries remain. End the turn now."}
            else:
                try:
                    router_selection.validate_answer(args, self.document)
                except BoardError as failure:
                    error = {"code": failure.code, "remainingRetries": MAX_SUBMIT_ATTEMPTS - rejected - 1,
                             "errors": failure.details.get("errors", []), "message": failure.message}
                    if "bound" in failure.details:
                        error["bound"] = failure.details["bound"]
                else:
                    error = None

            if error is None:
                row["ok"] = True
                response = {"data": {"accepted": True,
                                     "message": "Decision accepted. End the turn now."}}
                envelope = sign_snapshot_reply(self.configuration, row, response)
                wrapped = _result(envelope, ok=True, direct=key is not None)
                if len(canonical_json(wrapped).encode()) >= min(byte_limit, 1024):
                    raise ValueError("Snapshot acceptance exceeded its byte limit")
            else:
                row["errorCode"] = error["code"]
                envelope = self._sign_submit_error(row, error, direct=key is not None, byte_limit=byte_limit)
            _append_row(stream, row)
        return envelope, row["ok"]

    def _sign_submit_error(self, row, error, *, direct, byte_limit):
        detail_limit = 1024
        message = error["message"]
        details = error.get("errors", [])
        count = len(details)
        while True:
            error["message"] = message[:detail_limit]
            if "errors" in error:
                error["errors"] = [{key: value[:detail_limit] if isinstance(value, str) else value
                                    for key, value in detail.items()}
                                   for detail in details[:count]]
            envelope = sign_snapshot_reply(self.configuration, row, {"error": error})
            if len(canonical_json(_result(envelope, ok=False, direct=direct)).encode()) <= byte_limit:
                return envelope
            if detail_limit > 64:
                detail_limit //= 2
            elif count:
                count -= 1
            else:
                raise ValueError("Snapshot receipt configuration exceeded its byte limit")

    def mcp_call(self, tool_name: str, args: object) -> dict:
        envelope, ok = self.call(tool_name, args)
        return _result(envelope, ok=ok)

    def direct_call(self, tool_name: str, args: object, *, native_identity: dict, call_id: str) -> dict:
        envelope, ok = self.call(tool_name, args, native_identity=native_identity, call_id=call_id)
        return _result(envelope, ok=ok, direct=True)

    @staticmethod
    def _read_ledger(path: Path) -> dict:
        try:
            fd = private_dirs.open_regular_fd(path, os.O_RDONLY)
        except FileNotFoundError:
            return {}
        with os.fdopen(fd, "rb") as stream:
            locking.lock(stream.fileno(), shared=True)
            return _read_rows(stream)

    @classmethod
    def issued_micro_task_coverage(cls, invocation_root: Path) -> list[dict]:
        """Read issued pages for correction before native call evidence settles."""
        rows = cls._read_ledger(invocation_root / _LEDGER_NAME)
        return [row["coverage"] for row in rows.values()
                if row["ok"] is True and row["toolName"] == "query_micro_tasks" and row["coverage"]]

    def verify_calls(self, calls, native_roots, *, mcp_prefix: str = _MCP_PREFIX
                     ) -> VerifiedSnapshotCalls:
        """Pair complete mounted-tool calls and ledger rows in both directions.

        Each call supplies nativeIdentity, callId, toolName, arguments, result,
        started, completed and ok, all obtained from native root evidence.
        """
        try:
            roots = {canonical_json(root) for root in native_roots}
            unmatched = self._read_ledger(self.ledger)
            keys = set()
            accepted = {}
            submits = {}
            for call in calls:
                key = _call_key(call["nativeIdentity"], call["callId"])
                tool = call["toolName"]
                if (key[0] not in roots or key in keys
                        or call["started"] is not True or call["completed"] is not True):
                    raise ValueError
                # No suffix matching against an arbitrary external server.
                name = tool.removeprefix(mcp_prefix)
                if name not in self.tool_names:
                    raise ValueError
                receipt, response = verify_snapshot_reply(call["result"], self.configuration, name, ok=call["ok"])
                sequence = receipt["receiptSeq"]
                row = unmatched.pop(sequence)
                if (row["toolName"] != name or row["ok"] is not call["ok"]
                        or row["argsDigest"] != receipt["argsDigest"]
                        or row["argsDigest"] != snapshot_digest(call["arguments"])
                        or snapshot_digest(row["coverage"]) != receipt["coverageDigest"]
                        or row["directCall"] != (list(key) if name == tool else None)
                        or (not row["ok"] and row["coverage"])):
                    raise ValueError
                keys.add(key)
                if name == SUBMIT_DECISION:
                    submits[sequence] = (row, call, response)
                if row["ok"] and row["coverage"]:
                    accepted[sequence] = row["coverage"]
            if unmatched:
                raise ValueError
            submission = self._submission(submits) if SUBMIT_DECISION in self.tool_names else None
            return VerifiedSnapshotCalls(frozenset(keys), [accepted[seq] for seq in sorted(accepted)], submission)
        except (BoardError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
            raise ReceiptError(TOOL_EVIDENCE_UNVERIFIED, "Snapshot query ledger and native root calls do not match") from None


    def _submission(self, submits: dict) -> RunValue:
        accepted = None
        rejection = None
        validated = 0
        for sequence in sorted(submits):
            row, call, response = submits[sequence]
            if row["ok"]:
                if accepted is not None or validated >= MAX_SUBMIT_ATTEMPTS:
                    raise ValueError
                decision = router_selection.validate_answer(call["arguments"], self.document)
                accepted = decision, call["callId"]
                validated += 1
                continue
            error = response["error"]
            if row["errorCode"] != error["code"]:
                raise ValueError
            if error["code"] in _SUBMIT_LOCK_CODES:
                continue
            if accepted is not None or validated >= MAX_SUBMIT_ATTEMPTS:
                raise ValueError
            rejection = error
            validated += 1
        corrections = max(0, validated - 1)
        if accepted is not None:
            decision, call_id = accepted
            return RunValue(schema_status="valid", parsed=decision, call_id=call_id, correction_count=corrections)
        if rejection is not None:
            return RunValue(schema_status="invalid", rejection_code=rejection["code"],
                            rejection_bound=rejection.get("bound"), correction_count=corrections)
        return RunValue(schema_status="unsubmitted")


def _rpc(service: SnapshotService, request: dict) -> dict | None:
    if not isinstance(request, dict) or request.get("jsonrpc") != "2.0" or not isinstance(request.get("method"), str):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
    if "id" not in request:
        return None
    identifier = request["id"]
    if not (isinstance(identifier, str) and len(canonical_json(identifier).encode()) <= 128
            or type(identifier) is int and abs(identifier) < 2**53):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request ID"}}
    response = {"jsonrpc": "2.0", "id": identifier}
    method = request["method"]
    if method == "initialize":
        params = request.get("params", {})
        if not isinstance(params, dict):
            return {**response, "error": {"code": -32602, "message": "Invalid initialize parameters"}}
        version = params.get("protocolVersion")
        result = {"protocolVersion": version if version in ("2024-11-05", "2025-03-26", "2025-06-18") else "2025-06-18",
                  "capabilities": {"tools": {}},
                  "serverInfo": {"name": SNAPSHOT_MCP_SERVER_NAME, "version": "1"}}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": service.tools}
    elif method == "tools/call":
        params = request.get("params")
        if not isinstance(params, dict) or not isinstance(params.get("name"), str) or params["name"] not in service.tool_names:
            return {**response, "error": {"code": -32602, "message": "Unknown snapshot tool or invalid parameters"}}
        result = service.mcp_call(params["name"], params.get("arguments", {}))
    else:
        return {**response, "error": {"code": -32601, "message": "Method not found"}}
    return {**response, "result": result}


def publish_mcp_ready(directory: Path) -> None:
    """Publish the flushed tools/list fact once per private configuration directory."""
    publish_bytes(directory / MCP_READY_NAME, b'{"ready":true}', immutable=True)


def serve(service: SnapshotService, source, destination) -> None:
    """Serve newline-framed MCP on binary streams."""
    ready = False
    while line := source.readline(_MAX_REQUEST_BYTES + 1):
        listed = False
        if len(line) > _MAX_REQUEST_BYTES:
            while line and not line.endswith(b"\n"):
                line = source.readline(_MAX_REQUEST_BYTES + 1)
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Request too large"}}
        else:
            try:
                request = decode_strict_json(line.decode("utf-8"))
                # Reject lone surrogate code points before dispatch.
                canonical_json(request).encode()
            except (ValueError, RecursionError):
                reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
            else:
                reply = _rpc(service, request)
                listed = reply is not None and "result" in reply and request["method"] == "tools/list"
        if reply is not None:
            destination.write(canonical_json(reply).encode() + b"\n")
            destination.flush()
            if listed and not ready:
                publish_mcp_ready(service.ledger.parent)
                ready = True


if __name__ == "__main__":
    serve(SnapshotService.from_file(Path(sys.argv[1])), sys.stdin.buffer, sys.stdout.buffer)
