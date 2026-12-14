"""Publish and serve immutable attempt archives without locking the data stream."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import tarfile
from threading import Lock

from ...errors import BoardError
from ...json_codec import canonical_json, decode_strict_json
from ...paths import native_path
from ...private_dirs import _CREDENTIAL_FILES, attempt_root, linked, make_temporary_dir, remove_tree
from ...private_files import open_read, publish_bytes, read_bytes, sync_directory
from ...protocol.node_control import MAX_CONTROL_BYTES
from ...protocol.node_client import publish_node_artifact
from .ledger import Attempt, require_archive


_MAX_ARCHIVE_INPUT_BYTES = 1024**4


def fact_path(root: Path, reference: dict) -> Path:
    path = Path(reference["path"])
    if path.is_absolute():
        try:
            path = path.relative_to(root)
        except ValueError:
            raise BoardError("NODE_FILE_OUTSIDE_ROOT", "Fact file is outside its owning directory") from None
    if not path.parts or path.drive or ".." in path.parts:
        raise BoardError("NODE_FILE_OUTSIDE_ROOT", "Fact file is outside its owning directory")
    current = root
    for part in path.parts[:-1]:
        current /= part
        if linked(current):
            raise BoardError("NODE_FILE_OUTSIDE_ROOT", "Fact file has a linked parent")
    return root / path


def read_fact(root: Path, reference: dict, *, limit=MAX_CONTROL_BYTES) -> bytes:
    with open_read(fact_path(root, reference)) as stream:
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise BoardError("NODE_FILE_TOO_LARGE", "Fact file exceeds its size limit")
    if hashlib.sha256(raw).hexdigest() != reference["sha256"]:
        raise BoardError("NODE_FILE_MISMATCH", "Fact file does not match its digest")
    return raw


def publish_fact(directory: Path, name: str, data: bytes) -> dict:
    path = directory / name
    sha256 = hashlib.sha256(data).hexdigest()
    publish_bytes(path, data, immutable=True)
    return {"path": str(path), "sha256": sha256}


def stage_execution_artifacts(state, directory, binding, adapter, report):
    """Bind the attempt's ordinary evidence and sealed output to its receipt."""
    from ...protocol.workspace_manifest import read_record_reference

    task_id, attempt_id = binding['taskId'], binding['attemptId']
    evidence = state / 'attempts' / task_id / attempt_id
    private = attempt_root(state, adapter, task_id, attempt_id)
    paths = {evidence / name for name in ('turn-output.json', 'inquiry.results.jsonl')}
    ordinary = [*(report.get('logPaths') or {}).values(),
                *(item['location'] for item in report.get('artifacts', ()))]
    for location in ordinary:
        path = Path(location)
        if (path.is_relative_to(evidence) or path.is_relative_to(private)) and path.name not in _CREDENTIAL_FILES:
            paths.add(path)
    result = report.get('result') or {}
    for name in ('workspaceSeal', 'partialWorkspaceSeal'):
        if name not in result:
            continue
        reference = result[name]
        try:
            record = read_record_reference(state, reference)
        except BoardError:
            continue  # The Blackboard validates the original report at import.
        if record['taskId'] == task_id and record['attemptId'] == attempt_id:
            path = fact_path(state, reference['recordFile'])
            paths.update({path, path.with_suffix('.patch'), *path.parent.glob('cumulative-*.patch')})
    staged = []
    for source in sorted(paths):
        relative = source.relative_to(state)
        try:
            with open_read(fact_path(state, {'path': str(relative)})) as stream:
                staged.append(publish_node_artifact(stream, directory / 'board' / relative))
        except FileNotFoundError:
            continue  # Optional native evidence was never produced.
    return staged


class _HashedReader:
    def __init__(self, file):
        self.file = file
        self.digest = hashlib.sha256()

    def read(self, size):
        chunk = self.file.read(size)
        self.digest.update(chunk)
        return chunk


def _add_bytes(archive, name, data):
    from io import BytesIO

    entry = tarfile.TarInfo(name)
    entry.size = len(data)
    entry.mode = 0o600
    archive.addfile(entry, BytesIO(data))


class Archives:
    def __init__(self, root, ledger):
        self.root = root
        self.ledger = ledger
        self._locks = [Lock() for _ in range(64)]

    def recover(self):
        # The lifetime lock is held and the sink is still unpublished.
        for staging in native_path(self.root).glob("attempts/*/*/*/*/*/.archive-*"):
            shutil.rmtree(staging)
        for row in self.ledger.unsettled():
            key = Attempt.from_row(row)
            if row["status"] == "cleaning":
                self.cleanup(key, row["archive_sha256"])
            elif row["archive_sha256"] is None:
                self._recheck_ready(key)

    def _lock(self, key):
        return self._locks[hash(key) % len(self._locks)]

    def _path(self, key):
        return key.directory(self.root) / "archive"

    def _recheck_ready(self, key):
        # A single directory rename publishes both the archive and its ready
        # marker. If SQL did not commit, this record completes that publication.
        try:
            marker = decode_strict_json(read_bytes(self._path(key) / "archive.ready"))
        except FileNotFoundError:
            return None
        if marker["attempt"] != key.fact():
            raise BoardError("NODE_ARCHIVE_MISMATCH", "Ready marker belongs to a different attempt")
        self.ledger.record_archive(key, marker)
        return marker

    def submit(self, key, receipt, artifacts):
        row = self.ledger.get(key)
        if not json.loads(row["progress"]).get("identityConfirmed"):
            raise BoardError("NODE_IDENTITY_UNCONFIRMED", "Result requires acknowledged execution identity")
        directory = key.directory(self.root)
        source = directory / "files"
        inputs = []
        for index, reference in enumerate([receipt, *artifacts]):
            path = fact_path(source, reference)
            member = "receipt" if index == 0 else f"artifacts/{index}"
            inputs.append((path, {"entry": member, "path": PurePosixPath(*path.relative_to(source).parts).as_posix(),
                                  "sha256": reference["sha256"]}))
        manifest = {"version": 1, "attempt": key.fact(), "requestSha256": row["request_sha256"],
                    "files": [entry for _, entry in inputs]}
        manifest_bytes = canonical_json(manifest).encode()
        result_digest = hashlib.sha256(manifest_bytes).hexdigest()
        with self._lock(key):
            if self._already_archived(key, result_digest):
                return
        staging = make_temporary_dir(prefix=".archive-", directory=directory)
        try:
            archive_path = staging / "result.tar"
            with native_path(archive_path).open("x+b") as file:
                with tarfile.open(fileobj=file, mode="w") as archive:
                    _add_bytes(archive, "manifest.json", manifest_bytes)
                    total = 0
                    for path, fact in inputs:
                        with open_read(path) as stream:
                            entry = tarfile.TarInfo(fact["entry"])
                            entry.mode = 0o600
                            entry.size = os.fstat(stream.fileno()).st_size
                            total += entry.size
                            if total > _MAX_ARCHIVE_INPUT_BYTES:
                                raise BoardError("NODE_ARCHIVE_TOO_LARGE", "Archive exceeds node size limit")
                            checked = _HashedReader(stream)
                            archive.addfile(entry, checked)
                            if checked.digest.hexdigest() != fact["sha256"] or stream.read(1):
                                raise BoardError("NODE_FILE_MISMATCH", "Archive member does not match its digest")
                archive_size = file.tell()
                file.flush()
                os.fsync(file.fileno())
                file.seek(0)
                digest = hashlib.file_digest(file, "sha256").hexdigest()
            ready = {"attempt": key.fact(), "resultSha256": result_digest, "receiptSha256": receipt["sha256"],
                     "archiveSha256": digest, "archiveBytes": archive_size}
            publish_bytes(staging / "archive.ready", canonical_json(ready).encode(), immutable=True)
            with self._lock(key):
                if self._already_archived(key, result_digest):
                    return
                os.rename(native_path(staging), native_path(self._path(key)))
                sync_directory(directory)
                self.ledger.record_archive(key, ready)
        finally:
            if native_path(staging).exists():
                shutil.rmtree(native_path(staging))

    def _already_archived(self, key, result_digest):
        row = self.ledger.get(key)
        stored = row["result_sha256"]
        if stored is None and not row["stopped"]:
            ready = self._recheck_ready(key)
            stored = ready["resultSha256"] if ready else None
        if stored is not None:
            if result_digest != stored:
                raise BoardError("NODE_RESULT_CONFLICT", "An immutable result is already archived")
            return True
        if row["stopped"]:
            raise BoardError("ATTEMPT_STOPPED", "Execution already stopped without an archive")
        return False

    def observe_stop(self, key, reason, exit_code):
        with self._lock(key):
            # The process may have published since the observer entered its
            # OS scan. Read the marker anew, then settle from current SQL facts.
            self._recheck_ready(key)
            self.ledger.record_stop(key, reason, exit_code)

    @contextmanager
    def open(self, key, sha256):
        with self._lock(key):
            row = self.ledger.get(key)
            require_archive(row, sha256)
            if row["status"] != "archived":
                raise BoardError("NODE_ARCHIVE_NOT_FOUND", "Archive has been reclaimed")
            file = open_read(self._path(key) / "result.tar")
        with file:
            yield file

    def cleanup(self, key, sha256):
        with self._lock(key):
            if not self.ledger.begin_cleanup(key, sha256):
                return {"accepted": True, "status": "cleaned", "alreadyCleaned": True}
            path = native_path(self._path(key))
            remove_tree(key.directory(self.root) / "files")
            if path.exists():
                (path / "result.tar").unlink(missing_ok=True)
                (path / "archive.ready").unlink(missing_ok=True)
                path.rmdir()
            sync_directory(path.parent)
            self.ledger.finish_cleanup(key)
        return {"accepted": True, "status": "cleaned", "alreadyCleaned": False}
