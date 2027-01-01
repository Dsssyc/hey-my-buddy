"""Blackboard-side connections to execution nodes, independent of Board state."""
from collections.abc import Callable, Mapping
from contextlib import ExitStack, contextmanager, nullcontext
from dataclasses import dataclass, field
import hashlib
import os
from pathlib import Path, PurePosixPath
import threading
import time
import tarfile
from tempfile import NamedTemporaryFile
import uuid

import c_two as cc
from c_two import error as rpc_error

from ..errors import BoardError
from ..json_codec import canonical_json, decode_strict_json
from ..paths import native_path
from ..private_dirs import ensure_private_dir, linked
from ..private_files import open_read, read_bytes, sync_directory
from .node_control import (
    BOARD_ID_METADATA, INPUT_BINDING_METADATA, MAX_SNAPSHOT_BYTES, NODE_ID_METADATA,
    BoardInput, NodeControl, decode_catalog_snapshot, decode_chunk, decode_hint, decode_response, encode_envelope,
    node_transport_failed, validate_call_id, validate_node_identity,
)


_ATTEMPT_FIELDS = ("boardId", "nodeId", "taskId", "attemptId", "generation")


def attempt_binding(fact):
    return {field: fact[field] for field in _ATTEMPT_FIELDS}


def attempt_directory(root, fact):
    digest = hashlib.sha256(canonical_json(attempt_binding(fact)).encode()).hexdigest()[:32]
    return root / "attempts" / digest


def dispatch_input_path(root, fact, *, portable=False):
    return attempt_directory(root, fact) / ("input.tar" if portable else "execution-input.json")


STREAM_TIMEOUT_BASE_SECONDS = 30.0
STREAM_MIN_BYTES_PER_SECOND = 128 * 1024


def stream_transfer_timeout(size_bytes: int | None, *, base_seconds: float = STREAM_TIMEOUT_BASE_SECONDS) -> float:
    """Derive a finite total stream deadline from the bound payload size."""
    if isinstance(size_bytes, int) and not isinstance(size_bytes, bool) and size_bytes > 0:
        return base_seconds + size_bytes / STREAM_MIN_BYTES_PER_SECOND
    return base_seconds


def pull_board_input(endpoint, token, fact, destination, *, timeout=None, cancelled=None):
    """Retain only a complete, verified input on the receiving node."""
    effective_timeout = stream_transfer_timeout(fact.get("sizeBytes")) if timeout is None else timeout
    runtime = cc.Runtime(inherit_env=False)
    with ExitStack() as resources:
        resources.callback(runtime.shutdown, timeout=2)
        if endpoint["ipcRoot"] is not None:
            runtime.set_local_endpoint(root=endpoint["ipcRoot"])
        proxy = runtime.connect(BoardInput, address=endpoint["address"],
                                name=endpoint.get("name", BoardInput.__name__), timeout=5)
        resources.callback(cc.close, proxy)
        metadata = {BOARD_ID_METADATA: fact["boardId"], NODE_ID_METADATA: fact["nodeId"], "token": token,
                    INPUT_BINDING_METADATA: canonical_json(fact)}
        with cc.with_call_options(proxy, metadata=metadata, timeout=effective_timeout) as client, encode_envelope(fact) as request:
            stream = client.pull_input(request)
            try:
                return _download_chunks(stream, destination, fact["sha256"], size=fact["sizeBytes"],
                                        error_prefix="NODE_INPUT", cancelled=cancelled)
            finally:
                stream.close(timeout=2)


def private_node_path(root: Path, path: str) -> Path:
    relative = Path(path)
    if relative.is_absolute():
        try:
            relative = relative.relative_to(root)
        except ValueError:
            raise BoardError("NODE_FILE_OUTSIDE_ROOT", "Fact is outside its owning directory") from None
    if not relative.parts or relative.drive or ".." in relative.parts:
        raise BoardError("NODE_FILE_OUTSIDE_ROOT", "Fact is outside its owning directory")
    parent = root
    for part in relative.parts[:-1]:
        parent /= part
        if linked(parent):
            raise BoardError("NODE_FILE_OUTSIDE_ROOT", "Fact has a linked parent")
    return root / relative


def _download_chunks(stream, destination, sha256, *, size=None, error_prefix, cancelled=None):
    digest = hashlib.sha256()
    count = 0
    output = native_path(Path(destination).absolute())
    staging = None
    try:
        with NamedTemporaryFile(dir=output.parent, prefix=".node-stream-", delete=False) as file:
            staging = native_path(Path(file.name))
            for expected, chunk in enumerate(stream):
                with chunk:
                    if cancelled is not None and cancelled():
                        raise BoardError(f"{error_prefix}_CANCELLED", "Node stream was cancelled")
                    seq, data = decode_chunk(chunk)
                count += len(data)
                if seq != expected or not data:
                    raise BoardError(f"{error_prefix}_SEQUENCE", "Invalid node stream chunk sequence")
                if size is not None and count > size:
                    raise BoardError(f"{error_prefix}_MISMATCH", "Download exceeds the authorized size")
                file.write(data)
                digest.update(data)
            if digest.hexdigest() != sha256 or size is not None and count != size:
                raise BoardError(f"{error_prefix}_MISMATCH", "Download does not match its bound digest and size")
            file.flush()
            os.fsync(file.fileno())
        os.replace(staging, output)
        sync_directory(output.parent)
    finally:
        if staging is not None:
            staging.unlink(missing_ok=True)
    return Path(destination)


def publish_node_artifact(stream, destination, *, sha256=None):
    """Copy and verify an immutable file without loading large evidence into memory."""
    ensure_private_dir(destination.parent)
    output = native_path(destination.absolute())
    digest = hashlib.sha256()
    staging = None
    try:
        with NamedTemporaryFile(dir=output.parent, prefix=".node-fact-", delete=False) as pending:
            staging = native_path(Path(pending.name))
            for block in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(block)
                pending.write(block)
            actual = digest.hexdigest()
            if sha256 is not None and actual != sha256:
                raise BoardError("NODE_FILE_MISMATCH", "Archive member does not match its digest")
            pending.flush()
            os.fsync(pending.fileno())
        try:
            os.link(staging, output)
            sync_directory(output.parent)
        except FileExistsError:
            with open_read(output) as existing:
                if hashlib.file_digest(existing, "sha256").hexdigest() != actual:
                    raise BoardError("NODE_FILE_CONFLICT", "Another file occupies the immutable fact location") from None
    finally:
        if staging is not None:
            staging.unlink(missing_ok=True)
    return {"path": str(destination), "sha256": actual}


def archive_member_path(path):
    relative = PurePosixPath(path)
    if (relative.is_absolute() or not relative.parts or ".." in relative.parts
            or any("\\" in part or ":" in part for part in relative.parts)):
        raise BoardError("NODE_ARCHIVE_PATH", "Archive contains an invalid member path")
    return Path(*relative.parts)


def unpack_execution_archive(source, destination, *, binding, request_sha256, receipt_sha256, archive_kind, remote: bool = False):
    """Retain independently verified archive members under one Board-owned directory."""
    with tarfile.open(native_path(source), "r:") as archive:
        member = archive.next()
        if member is None or member.name != "manifest.json" or not member.isfile() or member.size > 1024 * 1024:
            raise BoardError("NODE_ARCHIVE_FORMAT", "Execution archive has no bounded manifest")
        with archive.extractfile(member) as stream:
            try:
                manifest = decode_strict_json(stream.read())
            except ValueError as error:
                raise BoardError("NODE_ARCHIVE_FORMAT", "Execution archive manifest is invalid JSON") from error
        if not isinstance(manifest, dict) or set(manifest) != {
                "version", "attempt", "requestSha256", "archiveKind", "files"}:
            raise BoardError("NODE_ARCHIVE_FORMAT", "Execution archive manifest fields are invalid")
        if (manifest["version"] != 2 or manifest["archiveKind"] != archive_kind
                or manifest["attempt"] != binding or manifest["requestSha256"] != request_sha256):
            raise BoardError("NODE_ARCHIVE_BINDING", "Archive manifest belongs to another dispatch")
        files = manifest["files"]
        if (not isinstance(files, list) or any(not isinstance(item, dict)
                or not isinstance(item.get("path"), str) or not isinstance(item.get("entry"), str)
                or not isinstance(item.get("sha256"), str) for item in files)):
            raise BoardError("NODE_ARCHIVE_FORMAT", "Execution archive manifest members are invalid")
        if not 1 <= len(files) <= 1025 or files[0]["sha256"] != receipt_sha256:
            raise BoardError("NODE_ARCHIVE_RECEIPT", "Archive receipt does not match the Node observation")
        paths = set()
        sources = set()
        members = []
        for index, reference in enumerate(files):
            member = archive.next()
            entry = "receipt" if index == 0 else f"artifacts/{index}"
            path = archive_member_path(reference["path"])
            original = reference.get("source")
            if (reference["entry"] != entry or member is None or member.name != entry or not member.isfile()
                    or path in paths or path.parts[0] in ("members.json", "result.tar")
                    or (index == 0) != (path == Path("result-receipt.json"))
                    or (index != 0 and (not isinstance(original, str) or not original or original in sources
                                        or len(original) > 4096 or "\0" in original))):
                raise BoardError("NODE_ARCHIVE_FORMAT", "Archive members disagree with the manifest")
            if remote and original is not None and (not isinstance(original, str) or original.startswith("/")
                                                    or "\\" in original or ":" in original):
                raise BoardError("NODE_ARCHIVE_FORMAT", "Remote archive member source must be relative")
            paths.add(path)
            sources.add(original)
            with archive.extractfile(member) as stream:
                publish_node_artifact(stream, private_node_path(destination, str(path)), sha256=reference["sha256"])
            members.append({"path": path.as_posix(), "sha256": reference["sha256"],
                            "sizeBytes": member.size, "source": original})
        if archive.next() is not None:
            raise BoardError("NODE_ARCHIVE_FORMAT", "Execution archive has an undeclared member")
    return members


@dataclass(frozen=True)
class NodeEndpoint:
    node_id: str
    address: str
    ipc_root: str | None
    name: str = "NodeControl"

    @classmethod
    def read_local(cls, path: Path):
        try:
            value = decode_strict_json(read_bytes(path))
        except FileNotFoundError as error:
            raise BoardError("NODE_ENDPOINT_MISSING", "Execution node endpoint is unavailable") from error
        return cls(value["nodeId"], value["address"], value["ipcRoot"], value["name"])


@dataclass(frozen=True)
class NodeTarget:
    token: str
    endpoint: Callable[[], NodeEndpoint]


@dataclass(eq=False)
class _Continuation:
    native: object
    raw: object
    close_lock: threading.Lock = field(default_factory=threading.Lock)
    retry_at: float | None = None


@dataclass
class _Lease:
    target: object
    raw: object
    reserved: bool = True

    def stream(self, native):
        with self.target.condition:
            continuation = self.target._register_continuation(native, self.raw)
            self.target.lease_count -= 1
            self.reserved = False
            return continuation


class _Target:
    def __init__(self, board_id, node_id, target, max_pending, timeout, close_timeout, backoff):
        self.board_id = board_id
        self.node_id = node_id
        self.config = target
        self.metadata = {BOARD_ID_METADATA: board_id, "token": target.token}
        self.max_pending = max_pending
        self.timeout = timeout
        self.close_timeout = close_timeout
        self.backoff = backoff
        self.condition = threading.Condition()
        self.runtime = cc.Runtime(inherit_env=False)
        self.endpoint_root = None
        self.configured = False
        self.raw = None
        self.relay_address = None
        self.subscription = None
        self.transition = False
        self.closed = False
        self.lease_count = 0
        self.continuations = set()
        self.next_open = 0.0
        self.delay = backoff
        self.opened_at = 0.0
        self.tracked = {}
        self.observations = {}

    def _slots(self):
        return self.lease_count + len(self.continuations)

    def slots(self):
        with self.condition:
            return self._slots()

    def _register_continuation(self, native, raw):
        continuation = _Continuation(native, raw)
        with self.condition:
            self.continuations.add(continuation)
        return continuation

    def release(self, continuation, *, poll=False):
        if not continuation.close_lock.acquire(blocking=not poll):
            return False
        try:
            with self.condition:
                if continuation not in self.continuations:
                    return True
                if poll and continuation.retry_at > time.monotonic():
                    return False
                continuation.retry_at = time.monotonic() + self.backoff
            # A timeout leaves the real Core operation held. Keep it in the
            # slot count across proxy generations until a close proves release.
            receipt = continuation.native.close(timeout=0 if poll else self.close_timeout)
            if receipt["completed"]:
                with self.condition:
                    self.continuations.remove(continuation)
            return receipt["completed"]
        finally:
            continuation.close_lock.release()

    def _reap(self):
        now = time.monotonic()
        with self.condition:
            due = [item for item in self.continuations if item.retry_at is not None and item.retry_at <= now]
        for item in due:
            self.release(item, poll=True)

    @contextmanager
    def lease(self):
        self._reap()
        with self.condition:
            if self.closed:
                raise BoardError("NODE_CLIENT_CLOSED", "Execution node client is closed")
            # Leave one slot to establish the subscription on initial connect
            # and reconnect. Until published, an opening also uses that slot.
            reserve = int(self.subscription is None)
            if self._slots() + reserve >= self.max_pending:
                raise BoardError("NODE_CALL_CAPACITY", "Execution node client has no free call slots")
            self.lease_count += 1
        lease = None
        try:
            lease = _Lease(self, self.connection())
            yield lease
        except rpc_error.CCBaseError as error:
            if lease is not None and node_transport_failed(error):
                self.retire(lease.raw)
            raise
        finally:
            with self.condition:
                if lease is None or lease.reserved:
                    self.lease_count -= 1
                self.condition.notify_all()

    def _back_off(self):
        now = time.monotonic()
        if now - self.opened_at >= max(5.0, self.delay * 2):
            self.delay = self.backoff
        self.next_open = now + self.delay
        self.delay = min(self.delay * 2, 5.0)
        self.opened_at = now

    def connection(self):
        until = time.monotonic() + self.timeout
        stale = None
        endpoint = None
        with self.condition:
            while self.transition and not self.closed:
                remaining = until - time.monotonic()
                if remaining <= 0:
                    raise BoardError("NODE_CONNECT_PENDING", "Execution node connection is changing")
                self.condition.wait(remaining)
            if self.closed:
                raise BoardError("NODE_CLIENT_CLOSED", "Execution node client is closed")
            if self.raw is not None:
                if self.relay_address is None:
                    return self.raw
                endpoint = self.config.endpoint()
                if endpoint.address == self.relay_address:
                    return self.raw
                stale = self.raw
                self.raw = self.subscription = None
            if stale is None and time.monotonic() < self.next_open:
                raise BoardError("NODE_RECONNECT_BACKOFF", "Execution node is in reconnect backoff")
            self.transition = True
        raw = None
        try:
            if stale is not None:
                self._close_raw(stale)
            if endpoint is None:
                endpoint = self.config.endpoint()
            if endpoint.node_id != self.node_id:
                raise BoardError("NODE_IDENTITY_MISMATCH", "Endpoint belongs to a different execution node")
            if not self.configured:
                if endpoint.ipc_root is not None:
                    self.runtime.set_local_endpoint(root=endpoint.ipc_root)
                self.endpoint_root = endpoint.ipc_root
                self.configured = True
            elif self.endpoint_root != endpoint.ipc_root:
                raise BoardError("NODE_ENDPOINT_DOMAIN_CHANGED", "Execution node changed its local IPC domain")
            raw = self.runtime.connect(NodeControl, address=endpoint.address, name=endpoint.name, timeout=self.timeout)
            with cc.with_call_options(raw, metadata=self.metadata) as client:
                subscription = self._register_continuation(client.node_changed(), raw)
            with self.condition:
                tracked = tuple(self.tracked.items())
            reconciled = {}
            for key, fact in tracked:
                reconciled[key] = self.unary(raw, "query_attempt", fact, timeout=self.timeout)
            with self.condition:
                if self.closed:
                    raise BoardError("NODE_CLIENT_CLOSED", "Execution node client is closed")
                self.raw = raw
                self.relay_address = endpoint.address if endpoint.address.startswith(("http://", "https://")) else None
                self.subscription = subscription
                self.observations.update(reconciled)
                self.opened_at = time.monotonic()
            return raw
        except BaseException:
            try:
                if raw is not None:
                    self._close_raw(raw)
            finally:
                with self.condition:
                    self._back_off()
            raise
        finally:
            with self.condition:
                self.transition = False
                self.condition.notify_all()

    def _close_raw(self, raw):
        with self.condition:
            handles = [item for item in self.continuations if item.raw is raw]
        with ExitStack() as closing:
            closing.callback(cc.close, raw)
            for item in handles:
                closing.callback(self.release, item)

    def retire(self, raw):
        with self.condition:
            if self.raw is not raw:
                return
            self.raw = None
            self.subscription = None
            self.transition = True
            self._back_off()
        try:
            self._close_raw(raw)
        finally:
            with self.condition:
                self.transition = False
                self.condition.notify_all()

    def close(self):
        with self.condition:
            self.closed = True
            self.condition.notify_all()
            raw = self.raw
        if raw is not None:
            self.retire(raw)
        self._reap()
        with self.condition:
            drained = not self.transition and self._slots() == 0
        return drained and self.runtime.shutdown(timeout=self.close_timeout)["completed"]

    def unary(self, raw, method, fact, *, timeout, call_id=None, request=None):
        with cc.with_call_options(raw, timeout=timeout, metadata=self.metadata) as client:
            operation = getattr(client, method)
            if call_id is not None:
                operation = cc.with_call_id(operation, call_id)
            with (encode_envelope(fact) if request is None else nullcontext(request)) as payload:
                with operation(payload) as response:
                    result = decode_response(method, response)
        for key in _ATTEMPT_FIELDS:
            if key in result and result[key] != fact[key]:
                raise BoardError("NODE_RESPONSE_BINDING", f"Execution node changed response {key}")
        if "requestSha256" in fact and result["requestSha256"] != fact["requestSha256"]:
            raise BoardError("NODE_RESPONSE_BINDING", "Execution node changed the dispatch digest")
        return result

    def track(self, fact):
        key = tuple(fact[field] for field in _ATTEMPT_FIELDS)
        with self.condition:
            self.tracked[key] = {field: fact[field] for field in _ATTEMPT_FIELDS}
        return key


class NodeClient:
    """One governed proxy and one hint subscription per target node.

    The owner can retry a refused connection after backoff, query the latest
    attempt state, and decide separately whether to retry a dispatch.
    """

    def __init__(self, board_id: str, targets: Mapping[str, NodeTarget], *, timeout=5.0,
                 close_timeout=0.25, max_pending=16, backoff=0.1):
        if max_pending < 2 or min(timeout, backoff) <= 0 or close_timeout < 0:
            raise ValueError("invalid execution node client limits")
        self.board_id = board_id
        self.targets = {}
        for node_id, target in targets.items():
            validate_node_identity(board_id, node_id)
            self.targets[node_id] = _Target(board_id, node_id, target, max_pending, timeout, close_timeout, backoff)

    def _target(self, fact):
        if fact["boardId"] != self.board_id:
            raise ValueError("request boardId belongs to a different client")
        return self.targets[fact["nodeId"]]

    def call(self, method: str, fact: dict, *, timeout=None):
        if method in {"dispatch_attempt", "pull_archive", "get_catalog_snapshot", "refresh_harnesses",
                      "node_changed"}:
            raise ValueError(f"use the dedicated client method for {method}")
        target = self._target(fact)
        with target.lease() as lease:
            result = target.unary(lease.raw, method, fact, timeout=target.timeout if timeout is None else timeout)
        if method == "cleanup_archive" and result["accepted"]:
            key = tuple(fact[field] for field in _ATTEMPT_FIELDS)
            with target.condition:
                target.tracked.pop(key, None)
                target.observations.pop(key, None)
        return result

    def dispatch_attempt(self, fact: dict, *, suffix=None, on_sending=None):
        target = self._target(fact)
        call_id = f"{self.board_id}_{uuid.uuid4().hex if suffix is None else suffix}"
        validate_call_id(call_id, board_id=self.board_id)
        with encode_envelope(fact) as request, target.lease() as lease:
            if on_sending is not None and on_sending() is False:
                return None
            target.track(fact)
            return target.unary(lease.raw, "dispatch_attempt", fact, timeout=target.timeout,
                                call_id=call_id, request=request)

    def query_attempt(self, fact: dict):
        target = self._target(fact)
        key = target.track(fact)
        result = self.call("query_attempt", fact)
        with target.condition:
            target.observations[key] = result
        return result

    def forget_attempt(self, fact):
        target = self._target(fact)
        key = tuple(fact[field] for field in _ATTEMPT_FIELDS)
        with target.condition:
            target.tracked.pop(key, None)
            target.observations.pop(key, None)

    def observations(self, node_id: str) -> list[dict]:
        target = self.targets[node_id]
        with target.condition:
            return [dict(fact) for fact in target.observations.values()]

    def pending_calls(self, node_id: str) -> int:
        return self.targets[node_id].slots()

    def next_change(self, node_id: str) -> int:
        target = self.targets[node_id]
        with target.lease() as lease:
            raw = lease.raw
            with target.condition:
                subscription = target.subscription
            if subscription is None or subscription.raw is not raw:
                raise rpc_error.ResourceClosed("Execution node proxy was retired")
            try:
                delivery = next(subscription.native)
            except StopIteration as error:
                raise rpc_error.ResourceClosed("Execution node hint subscription closed") from error
            with delivery.value as hint:
                return decode_hint(hint)

    @contextmanager
    def _stream(self, method, fact, *, timeout):
        target = self._target(fact)
        with target.lease() as lease:
            raw = lease.raw
            with cc.with_call_options(raw, timeout=timeout, metadata=target.metadata) as client:
                with encode_envelope(fact) as request:
                    native = getattr(client, method)(request)
                stream = lease.stream(native)
                try:
                    with target.condition:
                        if target.raw is not raw:
                            raise rpc_error.ResourceClosed("Execution node proxy was retired")
                    yield native
                finally:
                    target.release(stream)

    def archive_stream(self, fact: dict, *, timeout=None):
        return self._stream("pull_archive", fact, timeout=timeout)

    def _snapshot_stream(self, method: str, fact: dict, *, timeout: float):
        raw = bytearray()
        try:
            with self._stream(method, fact, timeout=timeout) as stream:
                for expected, chunk in enumerate(stream):
                    with chunk:
                        seq, data = decode_chunk(chunk)
                    if expected != seq or not data:
                        raise BoardError("NODE_CATALOG_SEQUENCE", "Invalid catalog snapshot chunk sequence")
                    if len(raw) + len(data) > MAX_SNAPSHOT_BYTES:
                        raise BoardError("NODE_CATALOG_TOO_LARGE", "Catalog snapshot exceeds its byte limit")
                    raw.extend(data)
            return decode_catalog_snapshot(bytes(raw))
        except rpc_error.CCBaseError as error:
            code = getattr(error, "details", {}).get("error_code", "NODE_CATALOG_STREAM")
            raise BoardError(code, "Catalog snapshot stream did not complete") from error
        except (ValueError, RecursionError) as error:
            raise BoardError("NODE_CATALOG_STREAM", "Catalog snapshot stream is incomplete or invalid") from error

    def get_catalog_snapshot(self, fact: dict, *, timeout=60):
        return self._snapshot_stream("get_catalog_snapshot", fact, timeout=timeout)

    def refresh_harnesses(self, fact: dict, *, timeout=120):
        return self._snapshot_stream("refresh_harnesses", fact, timeout=timeout)

    def set_local_buddy_enabled(self, fact: dict, *, timeout=30):
        return self.call("set_local_buddy_enabled", fact, timeout=timeout)

    def pull_archive(self, fact: dict, destination: Path, *, timeout=None) -> Path:
        effective_timeout = stream_transfer_timeout(fact.get("archiveBytes"), base_seconds=60.0) if timeout is None else timeout
        with self.archive_stream(fact, timeout=effective_timeout) as stream:
            return _download_chunks(stream, destination, fact["archiveSha256"], error_prefix="NODE_ARCHIVE")

    def close(self) -> bool:
        results = [target.close() for target in self.targets.values()]
        return all(results)
