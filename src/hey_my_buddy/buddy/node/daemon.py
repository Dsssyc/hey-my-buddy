"""Embedded execution node and its remote and execution RPC boundaries."""
from contextlib import ExitStack, contextmanager
import json
import os
from pathlib import Path
import platform
import secrets
import stat
import subprocess
import sys
import threading
import time
import uuid

import c_two as cc
from c_two import error as rpc_error

from ..harnesses import discovery, registry
from ... import workspace
from ...checkout_processes import removal_sibling
from ...errors import BoardError
from ...protocol.remote_redaction import RemotePathRedactor
from ...json_codec import canonical_json, decode_strict_json
from ...private_dirs import directory_chain, ensure_private_dir, linked, micro_task_root, remove_tree, session_record_path
from ...private_files import read_bytes
from ...paths import native_path
from ...protocol.c4_relay import read_private_json, write_private_json
from ...protocol.execution import fsync_json, private_adapter
from ...protocol.live import InquiryPayload, LiveRequest, MAX_OBSERVE_LIMIT
from ...protocol.node_client import private_node_path
from ...protocol.node_control import (
    BOARD_ID_METADATA,
    MAX_CHUNK_BYTES, MAX_FACT_ITEMS, MAX_SNAPSHOT_BYTES, NodeControl, NodeExecutionSink, decode_request,
    encode_chunk, encode_envelope, encode_hint,
    validate_call_id, validate_node_identity,
)
from ...state_root import check_state_root
from .archive import Archives, attempt_material, committed_inquiry
from .ledger import Attempt, Ledger, archive_view, stop_view
from .managed_workspaces import ManagedWorkspaces, _MEASURE_SECONDS, _now
from .supervisor import Supervisor


def _request(method, request, board_id, node_id):
    with request:
        fact = decode_request(method, request, board_id=board_id)
    if fact["nodeId"] != node_id:
        raise ValueError("request nodeId does not match this execution node")
    return fact


def _board_rpc(method):
    from inspect import isgeneratorfunction

    @contextmanager
    def errors(control):
        binding = {}
        try:
            yield binding
        except (OSError, BoardError) as error:
            board_id = binding.get("boardId")
            redactor = (control.node.workspace_redactor(board_id) if board_id is not None
                        else RemotePathRedactor(node_root=control.node.root))
            if isinstance(error, BoardError):
                code, message = error.code, error.message
            else:
                code, message = "NODE_IO_ERROR", f"Node I/O error: {error.strerror or type(error).__name__}"
            raise cc.error.ResourceExecutionError(redactor.redact_text(message), details={"error_code": code}) from None

    if isgeneratorfunction(method):
        def handler(control, request):
            with errors(control) as binding:
                fact = control._decode(method.__name__, request)
                binding.update(fact)
                for seq, data in enumerate(method(control, fact)):
                    yield encode_chunk(seq, data)
    else:
        def handler(control, request):
            with errors(control) as binding:
                fact = control._decode(method.__name__, request)
                binding.update(fact)
                return encode_envelope(method(control, fact))
    handler.operation = method
    return handler


class _BoardControl:
    def __init__(self, node):
        self.node = node

    def _decode(self, method, request):
        board = cc.current_call_context().extension
        fact = _request(method, request, board, self.node.node_id)
        if method == "dispatch_attempt":
            if "executionInput" not in fact:
                raise ValueError("remote dispatch requires structured executionInput")
            if "allocationId" not in fact:
                raise ValueError("remote dispatch requires allocationId")
        return self._check_ledger(fact)

    def _check_ledger(self, fact):
        if "ledgerId" in fact and fact["ledgerId"] != self.node.ledger.ledger_id:
            raise BoardError("NODE_LEDGER_MISMATCH", "Dispatch ledger identity does not match the request")
        return fact

    @_board_rpc
    def node_info(self, fact):
        reader = getattr(self.node, "catalog_digest_value", None)
        digest = reader() if reader is not None else None
        return {**fact, "nodeName": self.node.name, "pid": os.getpid(),
                "nodeBoardId": self.node.local_board_id,
                "ledgerId": self.node.ledger.ledger_id,
                "runtimeIdentity": self.node.runtime_id, "capacity": self.node.ledger.capacity,
                **({"runtime": self.node.runtime} if self.node.runtime else {}),
                "activeCount": self.node.ledger.active_count(fact["boardId"]),
                "platform": sys.platform, "arch": platform.machine(),
                **({"catalogDigest": digest} if digest is not None else {})}

    def _require_inbound_active(self, fact):
        if self.node.is_local_board(fact["boardId"]):
            return
        entry = self.node._configuration()["boards"].get(fact["boardId"])
        if not isinstance(entry, dict) or entry.get("state") != "active":
            raise BoardError("NODE_INBOUND_REVOKED", "Inbound authorization is not active")

    def _snapshot_chunks(self, snapshot):
        raw = canonical_json(snapshot).encode("utf-8")
        if len(raw) > MAX_SNAPSHOT_BYTES:
            raise BoardError("NODE_SNAPSHOT_TOO_LARGE", "Catalog snapshot exceeds its byte limit")
        for offset in range(0, len(raw), MAX_CHUNK_BYTES):
            yield raw[offset:offset + MAX_CHUNK_BYTES]

    @_board_rpc
    def dispatch_attempt(self, fact):
        with self.node._admission_lock:
            if self.node.upgrading():
                raise BoardError("UPGRADE_IN_PROGRESS", "Installation verification or recovery is in progress")
            if not self.node.is_local_board(fact["boardId"]):
                entry = self.node._configuration()["boards"].get(fact["boardId"])
                if not isinstance(entry, dict) or entry.get("state") != "active":
                    raise BoardError("NODE_INBOUND_REVOKED", "Inbound authorization is not active")
            result = self.node.ledger.dispatch(Attempt.from_fact(fact), fact, draining=self.node.draining)
        if result["status"] == "accepted":
            self.node.wake.set()
        return result

    @_board_rpc
    def query_attempt(self, fact):
        fact = fact | {"ledgerId": self.node.ledger.ledger_id}
        row = self.node.ledger.get(Attempt.from_fact(fact))
        if row is None:
            return {**fact, "status": "unknown", "stopped": False}
        result = {**fact, **stop_view(row), **archive_view(row), **json.loads(row["progress"]),
                  "cancelRequested": bool(row["cancel_requested"])}
        result["probeUnknown"] = bool(row["probe_unknown"])
        result["harnessProbeUnknown"] = bool(row["harness_probe_unknown"])
        if row["request_sha256"] is not None:
            result["requestSha256"] = row["request_sha256"]
        if row["exit_code"] is not None:
            result["exitCode"] = row["exit_code"]
        if row["stop_initiator"] is not None:
            result["stopInitiator"] = row["stop_initiator"]
            if row["stop_initiator"] == "node-owner" and row["archive_kind"] != "normal":
                result["terminationReason"] = "node-owner-stop"
        if row["cancel_requested"]:
            result["force"] = bool(row["force"])
        return result

    @_board_rpc
    def cancel_attempt(self, fact):
        key = Attempt.from_fact(fact)
        with self.node._admission_lock:
            row = self.node.ledger.get(key)
            if not self.node.is_local_board(key.board_id):
                entry = self.node._configuration()["boards"].get(key.board_id)
                if entry is None or (isinstance(entry, dict) and entry.get("state") == "draining-revoked" and row is None):
                    raise BoardError("NODE_INBOUND_REVOKED", "Inbound authorization cannot admit a new cancellation")
            grace = json.loads(row["launch"]).get("graceSeconds", 5.0) if row and row["launch"] else 5.0
            result = self.node.ledger.cancel(key, fact, default_grace=grace)
        self.node.wake.set()
        return result | {"ledgerId": self.node.ledger.ledger_id}

    @_board_rpc
    def pull_archive(self, fact):
        with self.node.archives.open(Attempt.from_fact(fact), fact["archiveSha256"]) as stream:
            yield from iter(lambda: stream.read(MAX_CHUNK_BYTES), b"")

    @_board_rpc
    def cleanup_archive(self, fact):
        key = Attempt.from_fact(fact)
        result = (self.node.archives.cleanup(key, fact["archiveSha256"])
                  if "archiveSha256" in fact else self.node.ledger.acknowledge_tombstone(key))
        self.node._finish_inbound_revocation(fact["boardId"])
        self.node.wake.set()
        return result

    @_board_rpc
    def send_inquiry(self, fact):
        key = Attempt.from_fact(fact)
        row = self.node.ledger.get(key)
        if row is None:
            return {"accepted": False}
        response = {"accepted": False}
        if not row["stopped"] and json.loads(row["progress"]).get("liveEndpoint"):
            client = self.node.supervisor.live_endpoint(key)
            if client is not None:
                try:
                    if "question" in fact:
                        request = LiveRequest(identity=client.identity, request_id=fact["inquiryId"], kind="inquiry",
                                              payload=InquiryPayload(question_id=fact["inquiryId"], question=fact["question"]))
                        result = client.request(request, timeout_ms=fact.get("timeoutMs", 3000))
                    else:
                        result = client.observe(limit=fact.get("observeLimit", MAX_OBSERVE_LIMIT),
                                                inquiry_id=fact.get("inquiryId"), timeout_ms=fact.get("waitMs", 3000),
                                                fields=fact.get("fields"))
                    response = {"accepted": result.get("observed") is True, "result": result}
                finally:
                    client.close()
        if "question" not in fact and "inquiryId" in fact:
            committed = committed_inquiry(self.node.root, key, fact["inquiryId"])
            if committed is not None:
                response["inquiry"] = committed
        return response

    @_board_rpc
    def get_catalog_snapshot(self, fact):
        self._require_inbound_active(fact)
        yield from self._snapshot_chunks(self.node.catalog_snapshot())

    @_board_rpc
    def refresh_harnesses(self, fact):
        if self.node.upgrading():
            raise BoardError("UPGRADE_IN_PROGRESS", "Installation verification or recovery is in progress")
        self._require_inbound_active(fact)
        if "harnesses" in fact:
            harnesses = fact["harnesses"]
        elif "harness" in fact:
            harnesses = [fact["harness"]]
        else:
            harnesses = None
        snapshot = self.node.refresh_catalog(harnesses)
        self.node._catalog_dirty = True
        self.node.wake.set()
        yield from self._snapshot_chunks(snapshot)

    @_board_rpc
    def set_local_buddy_enabled(self, fact):
        if self.node.upgrading():
            raise BoardError("UPGRADE_IN_PROGRESS", "Installation verification or recovery is in progress")
        self._require_inbound_active(fact)
        changes = (fact.get("changes") if "changes" in fact else
                   fact.get("buddies") if "buddies" in fact else fact.get("buddySettings"))
        result = self.node.set_local_buddies_enabled(changes)
        self.node._catalog_dirty = True
        self.node.wake.set()
        return result

    @_board_rpc
    def repo_refs(self, fact):
        board_id = fact["boardId"]
        with self.node.workspaces.lock:
            cache_id, repository = self.node.workspaces.git_cache(
                self.node.attempt_state(board_id), board_id, fact["projectId"], fact.get("allocationId"), None)
            if repository is None:
                return {"commits": [], "cacheId": None}
            return self._repo_commits(repository, cache_id)

    @staticmethod
    def _repo_commits(repository, cache_id):

        # The bounded command and clean environment keep deep Windows ref paths
        # inside core.longpaths and free of inherited GIT_ overrides.
        command, git_env = workspace._git_command(
            repository, "for-each-ref", f"--count={MAX_FACT_ITEMS}",
            "--format=%(objecttype) %(objectname) %(*objecttype) %(*objectname)", repository_only=True)
        try:
            output = subprocess.run(command, check=True, capture_output=True, text=True, env=git_env,
                                    timeout=10).stdout
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            raise BoardError("NODE_GIT_FAILED", "Execution node repository cache query failed") from None
        commits = set()
        for line in output.splitlines():
            kind, sha, peeled_kind, peeled_sha = line.split(" ")
            if kind == "commit":
                commits.add(sha)
            elif peeled_kind == "commit":
                commits.add(peeled_sha)
        return {"commits": sorted(commits), "cacheId": cache_id}

    @_board_rpc
    def cleanup_workspace(self, fact):
        return self.node.cleanup_workspace(fact["boardId"], fact["allocationId"], fact["ledgerId"],
                                           fingerprint=fact.get("fingerprint"),
                                           expect_missing=fact.get("expectMissing", False))

    @_board_rpc
    def inspect_workspaces(self, fact):
        return {"workspaces": self.node.workspaces.inspect(fact["boardId"], fact["allocationIds"])}

    @_board_rpc
    def delete_sessions(self, fact):
        local = self.node.is_local_board(fact["boardId"])
        state = self.node.attempt_state(fact["boardId"])
        if not local:
            state = private_node_path(self.node.root, str(state))
        records, trees = ((), ()) if local else self._deletion_paths(fact, state)
        grouped = {}
        for session in fact["sessions"]:
            # The local board also owns sessions that predate node ledgers.
            if local or self.node.ledger.owns_session(fact["boardId"], session["harness"], session["sessionId"]):
                grouped.setdefault(session["harness"], set()).add(session["sessionId"])
        deleted = []
        for name, identifiers in grouped.items():
            result = registry.adapter(name).delete_sessions(sorted(identifiers), state_dir=state)
            deleted.extend({"harness": name, "sessionId": identifier}
                           for identifier in sorted(identifiers) if result[identifier] in {"deleted", "already-gone"})
        if len(deleted) == len({(item["harness"], item["sessionId"]) for item in fact["sessions"]}):
            for path in records:
                native_path(path).unlink(missing_ok=True)
            for path in trees:
                remove_tree(path)
        return {"deleted": deleted}

    def _deletion_paths(self, fact, state):
        roots = fact.get("privateRoots", ())
        records = fact.get("sessionRecords", ())
        tasks = fact.get("attemptTasks", ())
        if self.node.ledger.deletion_material_in_use(
                fact["boardId"], set(tasks) | {item["taskId"] for item in roots},
                {item["attemptId"] for item in records}):
            raise BoardError("NODE_ATTEMPT_ACTIVE", "Attempt evidence of these tasks is still in use")
        files = [session_record_path(state, item["group"], item["attemptId"]) for item in records]
        trees = [micro_task_root(state, item["harness"], item["taskId"]) for item in roots]
        trees.extend(state / "attempts" / task_id for task_id in tasks)
        for path in [state, *files, *trees]:
            private_node_path(self.node.root, str(path))
            if linked(path):
                raise BoardError("NODE_FILE_OUTSIDE_ROOT", "Deletion target is linked")
        for path in files:
            try:
                mode = native_path(path).lstat().st_mode
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(mode):
                raise BoardError("NODE_FILE_OUTSIDE_ROOT", "Session record is not an ordinary file")
        return files, trees


class _ExecutionSink:
    def __init__(self, node):
        self.node = node

    def _decode(self, method, request):
        key = cc.current_call_context().extension
        fact = _request(method, request, key.board_id, key.node_id)
        if Attempt.from_fact(fact) != key:
            raise ValueError("execution credential belongs to a different attempt")
        return key, fact

    def submit_progress(self, request):
        key, fact = self._decode("submit_progress", request)
        self.node.supervisor.submit_progress(key, fact)
        self.node.wake.set()
        return encode_envelope({"accepted": True})

    def submit_result(self, request):
        key, fact = self._decode("submit_result", request)
        self.node.archives.submit(key, fact["receipt"], fact.get("artifacts", []))
        self.node.wake.set()
        return encode_envelope({"accepted": True})

    def cancel_state(self, request):
        key, _ = self._decode("cancel_state", request)
        row = self.node.ledger.get(key)
        result = {"cancelRequested": bool(row["cancel_requested"])}
        if row["cancel_requested"]:
            for output, column in (("reason", "cancel_reason"), ("stopInitiator", "stop_initiator"),
                                   ("stopPurpose", "stop_purpose")):
                if row[column] is not None:
                    result[output] = row[column]
            remaining = max(0.0, row["force_at"] - time.monotonic())
            result["graceSeconds"] = remaining
            result["force"] = bool(row["force"]) or remaining == 0
        return encode_envelope(result)

    def _delegate(self, method, request):
        key, fact = self._decode(method, request)
        try:
            if self.node.is_local_board(key.board_id):
                result = self.node.execution_operations[method](key, fact)
            elif method == "harness_prepare":
                return encode_envelope(self.node.prepare_harness(key, fact))
            else:
                raise BoardError("NODE_EXECUTION_OPERATION_UNBOUND", f"{method} has no local execution adapter")
        except BoardError as error:
            result = {"error": error.payload()}
        if method == "harness_prepare" and (health := result.get("harness")) is not None:
            unknown = health["status"] == "unknown" or (health.get("lastProbe") or {}).get("status") == "unknown"
            self.node.ledger.set_harness_probe(key, unknown)
            self.node.wake.set()
        return encode_envelope(result)

    def harness_prepare(self, request):
        return self._delegate("harness_prepare", request)

    def maintenance_answer(self, request):
        return self._delegate("maintenance_answer", request)

    def profile_answer(self, request):
        return self._delegate("profile_answer", request)


class NodeRuntime:
    def __init__(self, root: Path, *, local_board_id=None, board_state=None, node_identity=None,
                 local_input=None, execution_operations=None, relay_endpoint=None,
                 upgrading=lambda: False, catalog_snapshot=None, catalog_refresh=None, buddy_enable=None,
                 catalog_digest=None):
        self.root = root.absolute()
        self.local_board_id = local_board_id
        self.board_state = board_state
        self.node_identity = node_identity
        self.local_input = local_input
        self.runtime = None
        if local_board_id is not None:
            from ...install.runtime import runtime_identity
            self.runtime = runtime_identity()
        self.execution_operations = execution_operations or {}
        self.relay_endpoint = relay_endpoint
        self.upgrading = upgrading
        self.runtime_id = str(uuid.uuid4())
        self.draining = threading.Event()
        self.wake = threading.Event()
        self._closing = threading.Event()
        self._change = threading.Condition()
        self._sequence = 0
        self._admission_lock = threading.Lock()
        self._harness_locks = {name: threading.Lock() for name in registry.adapters()}
        self.cleaning_workspaces = set()
        self.cleaning_orphans = set()
        self._resources = ExitStack()
        self._publishers = {}
        self._publisher_lock = threading.Lock()
        self._catalog_snapshot_callback = catalog_snapshot
        self._catalog_refresh_callback = catalog_refresh
        self._buddy_enable_callback = buddy_enable
        self._catalog_digest_callback = catalog_digest
        self._catalog_dirty = False
        self._catalog_check_at = 0.0
        self._last_catalog_digest = None
        self.control = _BoardControl(self)

    def is_local_board(self, board_id):
        return self.local_board_id is not None and board_id == self.local_board_id

    def configure_catalog(self, *, snapshot=None, refresh=None, enable=None, digest=None):
        if snapshot is not None:
            self._catalog_snapshot_callback = snapshot
        if refresh is not None:
            self._catalog_refresh_callback = refresh
        if enable is not None:
            self._buddy_enable_callback = enable
        if digest is not None:
            self._catalog_digest_callback = digest
        self._catalog_dirty = True
        self.wake.set()

    def catalog_snapshot(self):
        if self._catalog_snapshot_callback is None:
            raise BoardError("NODE_CATALOG_UNAVAILABLE", "Execution node has no local Board catalog")
        return self._catalog_snapshot_callback()

    def refresh_catalog(self, harnesses=None):
        if self._catalog_refresh_callback is None:
            raise BoardError("NODE_CATALOG_UNAVAILABLE", "Execution node has no local Board catalog")
        return self._catalog_refresh_callback(harnesses)

    def catalog_digest_value(self):
        if self._catalog_digest_callback is None:
            return None
        return self._catalog_digest_callback()

    def set_local_buddies_enabled(self, changes):
        if self._buddy_enable_callback is None:
            raise BoardError("NODE_CATALOG_UNAVAILABLE", "Execution node has no local Board catalog")
        return self._buddy_enable_callback(changes)

    def attempt_state(self, board_id):
        return self.board_state if self.is_local_board(board_id) else self.root / "boards" / board_id

    def freeze_admissions(self):
        with self._admission_lock:
            self.draining.set()

    def unresolved(self):
        return [Attempt.from_row(row).fact() | {"status": row["status"], "stopped": bool(row["stopped"])}
                for row in self.ledger.unsettled()]

    def grant_inbound(self, record: dict) -> dict:
        board_id = record["boardId"]
        validate_node_identity(board_id, self.node_id)
        validate_node_identity(record["peerNodeId"], self.node_id)
        validate_node_identity(record["bridgeId"], self.node_id)
        token = record["token"]
        if (self.is_local_board(board_id) or not isinstance(token, str) or len(token) != 64
                or any(char not in "0123456789abcdef" for char in token)
                or not isinstance(record["peerNodeName"], str) or not 0 < len(record["peerNodeName"]) <= 128
                or not isinstance(record["pairedAt"], str) or not 0 < len(record["pairedAt"]) <= 64
                or record["state"] != "active"):
            raise BoardError("INVALID_ARGUMENT", "Invalid inbound authorization")
        entry = {field: record[field] for field in ("token", "peerNodeId", "peerNodeName", "pairedAt", "state", "bridgeId")}
        with self._admission_lock:
            config = self._configuration()
            if board_id in self.cleaning_orphans:
                raise BoardError("NOT_READY", "Inbound workspace reclamation is in progress")
            previous = config["boards"].get(board_id)
            previous_token = previous if isinstance(previous, str) else previous["token"] if previous else None
            if previous_token is not None and previous_token != token:
                raise BoardError("NODE_INBOUND_CONFLICT", "Inbound authorization cannot rotate during retry")
            if isinstance(previous, dict) and previous != entry:
                raise BoardError("NODE_INBOUND_CONFLICT", "Inbound authorization changed during retry")
            if previous != entry:
                self.ledger.rotate_inbound_storage_epoch(board_id)
                updated = dict(config)
                updated["boards"] = config["boards"] | {board_id: entry}
                write_private_json(self.root / "node-config.json", updated)
        return {"boardId": board_id, **entry}

    def revoke_inbound(self, board_id: str) -> dict:
        validate_node_identity(board_id, self.node_id)
        if self.is_local_board(board_id):
            raise BoardError("FORBIDDEN", "Local board authorization cannot be revoked as a peer")
        with self._admission_lock:
            config = self._configuration()
            if board_id not in config["boards"]:
                return {"boardId": board_id, "state": "revoked"}
            original = config["boards"][board_id]
            peer_node_id = original.get("peerNodeId") if isinstance(original, dict) else None
            pending = self.ledger.inbound_pending(board_id)
            updated = dict(config)
            updated["boards"] = dict(config["boards"])
            if pending:
                entry = updated["boards"][board_id]
                updated["boards"][board_id] = entry if isinstance(entry, str) else entry | {"state": "draining-revoked"}
                state = "draining-revoked"
            else:
                del updated["boards"][board_id]
                state = "revoked"
            write_private_json(self.root / "node-config.json", updated)
            live_keys = [Attempt.from_row(row) for row in self.ledger.live_for_board(board_id)]
            for key in live_keys:
                self.ledger.cancel(key, {"force": True, "reason": "node-owner-stop",
                                         "stopInitiator": "node-owner", "stopPurpose": "end"})
            if live_keys:
                self.wake.set()
        return {"boardId": board_id, "state": state, "peerNodeId": peer_node_id}

    def _finish_inbound_revocation(self, board_id: str) -> None:
        if self.is_local_board(board_id):
            return
        with self._admission_lock:
            config = self._configuration()
            entry = config["boards"].get(board_id)
            if not isinstance(entry, str) and (not isinstance(entry, dict) or entry.get("state") != "draining-revoked"):
                return
            if self.ledger.inbound_pending(board_id):
                return
            updated = dict(config)
            updated["boards"] = dict(config["boards"])
            updated["boards"].pop(board_id, None)
            write_private_json(self.root / "node-config.json", updated)

    def list_inbound_peers(self) -> list[dict]:
        config = self._configuration()
        peers = []
        for board_id, entry in sorted(config["boards"].items()):
            if self.is_local_board(board_id):
                continue
            metadata = entry if isinstance(entry, dict) else {}
            peers.append({
                "boardId": board_id,
                "bridgeId": metadata.get("bridgeId"),
                "peerNodeId": metadata.get("peerNodeId"),
                "peerNodeName": metadata.get("peerNodeName"),
                "pairedAt": metadata.get("pairedAt"),
                "state": metadata.get("state", "draining-revoked"),
                "activeCount": self.ledger.active_count(board_id),
            })
        return peers

    def list_inbound_attempts(self, *, limit: int = 100) -> list[dict]:
        if type(limit) is not int or not 1 <= limit <= 100:
            raise BoardError("INVALID_ARGUMENT", "Inbound list limit must be 1 through 100")
        peers = self._configuration()["boards"]
        result = []
        for row in self.ledger.inbound(self.local_board_id, limit=limit):
            key = Attempt.from_row(row)
            result.append(key.fact() | {
                "ledgerId": self.ledger.ledger_id,
                "sourceNodeName": (peers.get(key.board_id) or {}).get("peerNodeName")
                                  if isinstance(peers.get(key.board_id), dict) else None,
                "status": row["status"], "stopped": bool(row["stopped"]),
                "cancelRequested": bool(row["cancel_requested"]),
                "stopInitiator": row["stop_initiator"],
                "terminationReason": "node-owner-stop" if row["stop_initiator"] == "node-owner"
                                     and row["archive_kind"] != "normal" else None,
                "acceptedAt": row["accepted_at"], "startedAt": row["started_at"],
                "finishedAt": row["finished_at"], "displayHarness": row["display_harness"],
                "displayModel": row["display_model"],
            })
        return result

    def stop_inbound_attempt(self, binding: dict, *, ledger_id: str) -> dict:
        if set(binding) != {"boardId", "nodeId", "taskId", "attemptId", "generation"}:
            raise BoardError("INVALID_ARGUMENT", "Stop requires a complete attempt binding")
        key = Attempt.from_fact(binding)
        if (self.is_local_board(key.board_id) or key.node_id != self.node_id
                or ledger_id != self.ledger.ledger_id):
            raise BoardError("NODE_STOP_BINDING", "Inbound stop does not bind this node ledger")
        row = self.ledger.get(key)
        if row is None:
            raise BoardError("NODE_ATTEMPT_MISSING", "Inbound attempt does not exist")
        if not row["stopped"]:
            self.ledger.cancel(key, {"force": True, "reason": "node-owner-stop",
                                     "stopInitiator": "node-owner", "stopPurpose": "end"})
            self.wake.set()
            row = self.ledger.get(key)
        return {**key.fact(), "ledgerId": self.ledger.ledger_id,
                **stop_view(row), **archive_view(row), "stopInitiator": row["stop_initiator"],
                "terminationReason": "node-owner-stop" if row["stop_initiator"] == "node-owner"
                                     and row["archive_kind"] != "normal" else None}

    def _load(self):
        path = self.root / "node-config.json"
        try:
            config = read_private_json(path)
        except FileNotFoundError:
            if self.node_identity is None:
                raise
            config = self.node_identity | {"boards": {}}
            write_private_json(path, config)
        self.node_id = config["nodeId"]
        if self.node_identity is not None:
            if self.node_id != self.node_identity["nodeId"]:
                raise BoardError("NODE_IDENTITY_MISMATCH", "Local node identity differs from its ledger configuration")
            # Local name and capacity come from the board. Legacy local credentials
            # stay on disk so the previous runtime can still recover them.
            effective = config | self.node_identity
        else:
            effective = config
        self.name = effective["nodeName"]
        boards = config["boards"]
        self.relay_route = f"hmb-node-{self.node_id}"
        capacity = effective["capacity"]
        validate_node_identity(self.node_id, self.node_id)
        if not isinstance(self.name, str) or not self.name or type(capacity) is not int or not 1 <= capacity <= 256:
            raise ValueError("invalid node name or node capacity")
        tokens = []
        for board, entry in boards.items():
            validate_node_identity(board, self.node_id)
            token = entry if isinstance(entry, str) else entry.get("token") if isinstance(entry, dict) else None
            if not isinstance(token, str) or len(token) != 64 or any(char not in "0123456789abcdef" for char in token):
                raise ValueError("board token must be 32 bytes encoded as lowercase hex")
            if isinstance(entry, dict):
                if entry.get("state") not in ("active", "draining-revoked"):
                    raise ValueError("inbound authorization has an invalid state")
                if set(entry) == {"token", "state"} and entry["state"] == "draining-revoked":
                    pass  # A legacy string grant can drain without inventing peer identity.
                elif set(entry) == {"token", "state", "bridgeId"} and entry["state"] == "draining-revoked":
                    validate_node_identity(entry["bridgeId"], self.node_id)
                elif set(entry) == {"token", "peerNodeId", "peerNodeName", "pairedAt", "state", "bridgeId"}:
                    validate_node_identity(entry["bridgeId"], self.node_id)
                    validate_node_identity(entry["peerNodeId"], self.node_id)
                    if (not isinstance(entry["peerNodeName"], str) or not 0 < len(entry["peerNodeName"]) <= 128
                            or not isinstance(entry["pairedAt"], str) or not 0 < len(entry["pairedAt"]) <= 64):
                        raise ValueError("inbound authorization has invalid metadata")
                else:
                    raise ValueError("inbound authorization has incomplete metadata")
            tokens.append(token)
            ensure_private_dir(self.root / "inbox" / board)
        if len(set(tokens)) != len(tokens):
            raise ValueError("board credentials must be distinct")
        if "ledgerId" in config:
            validate_node_identity(self.node_id, config["ledgerId"])
        self.ledger = Ledger(self.root / "node.sqlite3", self.node_id, capacity, ledger_id=config.get("ledgerId"))
        if "ledgerId" not in config:
            try:
                validate_node_identity(self.node_id, self.ledger.ledger_id)
                fsync_json(path, config | {"ledgerId": self.ledger.ledger_id})
            except BaseException:
                self.ledger.close()
                raise
        self.workspaces = ManagedWorkspaces(self.root, self.ledger, self._configuration, board_state=self.board_state)
        try:
            self.workspaces.import_legacy()
        except BaseException:
            self.ledger.close()
            raise
        for board_id, entry in boards.items():
            if isinstance(entry, str) or (isinstance(entry, dict) and entry.get("state") == "draining-revoked"):
                self._finish_inbound_revocation(board_id)

    def _supervisor(self):
        return Supervisor(self.root, self.ledger, self.archives, self._closing, board_state=self.board_state,
                          local_board_id=self.local_board_id, fetch_input=self.fetch_input, wake=self.wake.set,
                          managed=self.workspaces)

    def fetch_input(self, key, reference, destination, *, cancelled=None):
        from ...protocol.node_client import pull_board_input

        if self.is_local_board(key.board_id):
            return self.local_input(key.fact() | reference, destination)
        config = self._configuration()
        entry = config["boards"].get(key.board_id)
        bridge_id = entry.get("bridgeId") if isinstance(entry, dict) else None
        if bridge_id is None:
            raise BoardError("NODE_INPUT_UNAVAILABLE", "Execution node has no bridge for this board")
        if self.relay_endpoint is None:
            raise BoardError("NODE_INPUT_UNAVAILABLE", "Execution node is offline")
        relay = self.relay_endpoint(bridge_id)
        endpoint = {"address": relay["url"], "ipcRoot": relay["ipcRoot"],
                    "name": f"hmb-board-input-{key.board_id}"}
        token = entry if isinstance(entry, str) else entry.get("token") if isinstance(entry, dict) else None
        if token is None:
            raise BoardError("NODE_INPUT_UNAVAILABLE", "Execution node has no credential for this board")
        pull_board_input(endpoint, token, key.fact() | reference, destination, cancelled=cancelled)

    def prepare_harness(self, key, fact):
        material = attempt_material(self.root, key)
        if material is None:
            raise BoardError("NODE_INPUT_UNAVAILABLE", "Execution has no prepared launch input")
        name = private_adapter(material["claim"])
        request = {"retry": fact.get("retry", False), "failedOnly": fact.get("failedOnly", False),
                   "healthRevision": fact.get("healthRevision")}
        if request["retry"] and request["failedOnly"]:
            raise BoardError("INVALID_ARGUMENT", "A failure report cannot also request a retry")
        with self._harness_locks[name]:
            previous = self.ledger.harness_preparation(key, fact["commandId"], request)
            if previous is not None:
                return previous
            state = ensure_private_dir(self.root / "boards" / key.board_id)
            found = None if request["failedOnly"] else discovery.discover(
                name, state_dir=state, manual_path=material.get("harnessPath"),
                environment=os.environ | {"HMB_STATE_DIR": str(state)})
            result = self.ledger.record_harness_preparation(key, fact["commandId"], name, request, found)
        self.wake.set()
        return result

    def workspace_root(self, **params):
        with self._admission_lock, self.workspaces.lock:
            config = self._configuration()
            if "path" in params:
                self.workspaces.configure_root(config, params["path"])
                write_private_json(self.root / "node-config.json", config)
            return self.workspaces.root_view(config, self.local_board_id)

    def workspace_redactor(self, board_id):
        redactor = RemotePathRedactor(node_root=self.root)
        redactor.add_managed_paths(self.workspaces.redaction_paths(board_id))
        return redactor

    def _inbound_active(self, board_id):
        entry = self._configuration()["boards"].get(board_id)
        return self.is_local_board(board_id) or isinstance(entry, dict) and entry["state"] == "active"

    def inbound_workspace_leftovers(self):
        with self._admission_lock:
            with self.ledger.connection() as db:
                rows = db.execute("SELECT * FROM managed_workspaces WHERE state!='retired'").fetchall()
            workspaces = [{"boardId": row["board_id"], "allocationId": row["allocation_id"],
                           "kind": row["kind"], "path": str(path), "state": row["state"],
                           "authorizationEpoch": self.ledger.inbound_storage_epoch(row["board_id"]),
                           "eligible": not self.ledger.active_count_for_workspace(row["board_id"], row["allocation_id"])}
                          for row in rows if not self._inbound_active(row["board_id"])
                          and (path := self.workspaces.leftover_path(row)) is not None]
        caches = [{"boardId": row["board_id"], "cacheId": row["cache_id"], "path": row["path"]}
                  for row in self.workspaces.old_caches()]
        return {"ledgerId": self.ledger.ledger_id, "workspaces": workspaces, "caches": caches}

    def cleanup_inbound_workspace(self, board_id, allocation_id, ledger_id, authorization_epoch, *, fingerprint=None):
        return self.cleanup_workspace(board_id, allocation_id, ledger_id, fingerprint=fingerprint,
                                      authorization_epoch=authorization_epoch)

    def cleanup_old_cache(self, board_id, cache_id, ledger_id):
        if ledger_id != self.ledger.ledger_id:
            raise BoardError("NODE_LEDGER_MISMATCH", "Repository cleanup requires the original node ledger")
        return self.workspaces.remove_old_cache(board_id, cache_id)

    def cleanup_workspace(self, board_id, allocation_id, ledger_id, *, fingerprint=None,
                          expect_missing=False, authorization_epoch=None):
        if ledger_id != self.ledger.ledger_id:
            raise BoardError("NODE_LEDGER_MISMATCH", "Workspace cleanup requires the original node ledger")
        binding = (board_id, allocation_id)
        orphan = authorization_epoch is not None
        with self._admission_lock:
            if orphan and self.ledger.inbound_storage_epoch(board_id) != authorization_epoch:
                return {"accepted": False, "cleaned": False}
            if orphan == self._inbound_active(board_id):
                return {"accepted": False, "cleaned": False}
            if (binding in self.cleaning_workspaces or board_id in self.cleaning_orphans
                    or self.ledger.active_count_for_workspace(*binding)):
                return {"accepted": False, "cleaned": False}
            row = self.ledger.managed_workspace(*binding)
            if row is None:
                if orphan or self.workspaces.has_legacy_request(self.attempt_state(board_id), allocation_id):
                    return {"accepted": False, "cleaned": False}
                retired = self.ledger.retire_unmaterialized_workspace(*binding, retired_at=_now())
                return {"accepted": retired, "cleaned": retired}
            if row["state"] == "retired":
                return {"accepted": True, "cleaned": True}
            started_from_active = row["state"] == "active"
            if started_from_active:
                if expect_missing:
                    try:
                        presence = self.workspaces._workspace_presence(row)
                    except (OSError, BoardError, ValueError):
                        presence = "unknown"
                    if presence != "missing":
                        return {"accepted": False, "cleaned": False}
                if fingerprint is not None:
                    measured = self.workspaces.measure(row, allocation_id, time.monotonic() + _MEASURE_SECONDS)
                    if measured["fingerprint"] != fingerprint:
                        return {"accepted": False, "cleaned": False}
                with self.ledger.write() as db:
                    db.execute("UPDATE managed_workspaces SET state='clearing' WHERE board_id=? AND allocation_id=?",
                               binding)
                row = self.ledger.managed_workspace(*binding)
            self.cleaning_workspaces.add(binding)
            if orphan:
                self.cleaning_orphans.add(board_id)
        try:
            cleaned = self.workspaces.remove(row, check_idle=True)
            if cleaned:
                with self.ledger.write() as db:
                    db.execute("UPDATE managed_workspaces SET state='retired',retired_at=?"
                               " WHERE board_id=? AND allocation_id=?", (_now(), *binding))
            return {"accepted": True, "cleaned": cleaned}
        except BoardError as error:
            if error.code not in {"NOT_READY", "WORKSPACE_BUSY"}:
                raise
            work = Path(row["work_dir"])
            if (started_from_active and directory_chain(work)
                    and not workspace._path_present(removal_sibling(work))):
                with self._admission_lock, self.ledger.write() as db:
                    db.execute("UPDATE managed_workspaces SET state='active' WHERE board_id=? AND allocation_id=?",
                               binding)
                raise BoardError("WORKSPACE_BUSY", error.message) from error
            return {"accepted": True, "cleaned": False}
        finally:
            with self._admission_lock:
                self.cleaning_workspaces.remove(binding)
                if orphan:
                    self.cleaning_orphans.remove(board_id)

    def _configuration(self):
        config = read_private_json(self.root / "node-config.json")
        if config["nodeId"] != self.node_id or config["ledgerId"] != self.ledger.ledger_id:
            raise BoardError("NODE_IDENTITY_MISMATCH", "Running execution node identity is immutable")
        return config

    def _board_admission(self, context, *, bridge_id):
        board = context.metadata.get(BOARD_ID_METADATA)
        if self.is_local_board(board):
            return cc.AdmissionDecision.deny("remote callers cannot use the local board identity")
        supplied = context.metadata.get("token")
        try:
            config = self._configuration()
            entry = config["boards"].get(board)
            expected = entry if isinstance(entry, str) else entry.get("token") if isinstance(entry, dict) else None
        except (OSError, ValueError, KeyError, BoardError):
            return cc.AdmissionDecision.deny("node board credential unavailable")
        if not isinstance(expected, str) or supplied is None or not secrets.compare_digest(
                supplied.encode(), expected.encode()):
            return cc.AdmissionDecision.deny("node board credential refused")
        if isinstance(entry, dict) and entry.get("bridgeId") != bridge_id:
            return cc.AdmissionDecision.deny("node board bridge refused")
        if ((isinstance(entry, str) or entry.get("state") == "draining-revoked")
                and context.target not in {"query_attempt", "cancel_attempt", "pull_archive", "cleanup_archive"}):
            return cc.AdmissionDecision.deny("inbound authorization is draining")
        if context.target == "dispatch_attempt" and context.call_id is None:
            return cc.AdmissionDecision.deny("dispatch requires a board-owned call_id")
        if context.call_id is not None:
            try:
                validate_call_id(context.call_id, board_id=board)
            except ValueError as error:
                return cc.AdmissionDecision.deny(str(error))
        return cc.AdmissionDecision.allow(extension=board)

    def _execution_admission(self, context):
        token = context.metadata.get("token", "")
        if context.transport != "ipc" or len(token) != 64:
            return cc.AdmissionDecision.deny("node execution credential refused")
        key = self.ledger.execution_key(token)
        if key is None:
            return cc.AdmissionDecision.deny("node execution credential refused")
        return cc.AdmissionDecision.allow(extension=key)

    def _register(self, resources, contract, implementation, endpoint_dir, admission):
        runtime = cc.Runtime(inherit_env=False)
        ipc_root = None if os.name == "nt" else str(ensure_private_dir(self.root / endpoint_dir))
        runtime.set_local_endpoint(root=ipc_root)
        runtime.set_server(admission_hook=admission, max_payload_size=2 * MAX_CHUNK_BYTES,
                           outcome_max_retained_bytes=4 * MAX_CHUNK_BYTES)
        resources.callback(self._shutdown, runtime)
        registration = runtime.register(contract, implementation, name=contract.__name__,
                                        concurrency=cc.ConcurrencyConfig(mode="parallel"))
        return registration, {"address": runtime.server_address(), "ipcRoot": ipc_root, "name": contract.__name__,
                              "runtimeIdentity": self.runtime_id}

    @staticmethod
    def _shutdown(runtime):
        receipt = runtime.shutdown(timeout=5)
        if not receipt["completed"]:
            raise RuntimeError(f"Node IPC shutdown did not complete: {receipt}")

    def register_relay(self, runtime, *, bridge_id):
        registration = runtime.register(NodeControl, self.control, name=self.relay_route,
                                        concurrency=cc.ConcurrencyConfig(mode="parallel"))
        generation = uuid.uuid4().hex
        with self._publisher_lock:
            self._publishers[(bridge_id, generation)] = registration.publisher("node_changed")
        self.wake.set()
        return generation

    def unregister_relay(self, bridge_id, generation):
        with self._publisher_lock:
            self._publishers.pop((bridge_id, generation), None)

    def start(self):
        self.root = check_state_root(self.root, create=True)
        sink_endpoint = self.root / "sink.json"
        with ExitStack() as resources:
            self._load()
            resources.callback(self.ledger.close)
            self.archives = self._archives()
            self.archives.recover()
            self.supervisor = self._supervisor()
            resources.callback(self.supervisor.close)
            _, private = self._register(resources, NodeExecutionSink, _ExecutionSink(self), "exec-ipc",
                                        self._execution_admission)
            fsync_json(sink_endpoint, private)
            resources.callback(sink_endpoint.unlink, missing_ok=True)
            monitor = threading.Thread(target=self._monitor, name="execution-monitor")
            monitor.start()
            resources.callback(monitor.join)
            self._resources = resources.pop_all()

    def _archives(self):
        return Archives(self.root, self.ledger, local_board_id=self.local_board_id)

    def close(self):
        self.freeze_admissions()
        self._closing.set()
        self.wake.set()
        with self._change:
            self._change.notify_all()
        self._resources.close()

    def _monitor(self):
        last = {}
        while not self._closing.is_set():
            self.wake.clear()
            self.supervisor.tick()
            seq = self.ledger.sequence()
            if self._sequence != seq:
                for board_id, entry in self._configuration()["boards"].items():
                    if isinstance(entry, str) or (isinstance(entry, dict) and entry["state"] == "draining-revoked"):
                        self._finish_inbound_revocation(board_id)
            with self._change:
                if self._sequence != seq:
                    self._sequence = seq
                    self._change.notify_all()
            catalog_digest = self._last_catalog_digest
            if self._catalog_digest_callback is not None:
                moment = time.monotonic()
                if self._catalog_dirty or moment >= self._catalog_check_at:
                    try:
                        catalog_digest = self._catalog_digest_callback()
                    except Exception:
                        catalog_digest = self._last_catalog_digest
                    self._last_catalog_digest = catalog_digest
                    self._catalog_dirty = False
                    self._catalog_check_at = moment + 0.5
            with self._publisher_lock:
                publishers = tuple(self._publishers.items())
            active = {key for key, _ in publishers}
            last = {key: value for key, value in last.items() if key in active}
            for key, publisher in publishers:
                if last.get(key) == (seq, catalog_digest):
                    continue
                try:
                    with encode_hint(seq) as hint:
                        publisher.publish(hint)
                except rpc_error.CCBaseError:
                    pass  # The relay supervisor may be replacing this registration.
                else:
                    last[key] = (seq, catalog_digest)
            self.wake.wait(0.05 if self.ledger.active_count() else 0.5)

    def next_change(self, previous):
        with self._change:
            self._change.wait_for(lambda: self._sequence != previous or self._closing.is_set(), timeout=0.5)
            return self._sequence
