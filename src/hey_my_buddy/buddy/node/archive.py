"""Publish and serve immutable attempt archives without locking the data stream."""
from contextlib import contextmanager
from datetime import datetime, timezone
import errno
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import tarfile
from threading import Lock
from tempfile import TemporaryFile

from ...errors import BoardError
from ...json_codec import canonical_json, decode_strict_json
from ...paths import native_path
from ...private_dirs import _CREDENTIAL_FILES, attempt_root, ensure_private_dir, make_temporary_dir, remove_tree
from ...private_files import open_read, publish_bytes, read_bytes, sync_directory
from ...protocol.execution import RECEIPT, fsync_json, private_adapter, read_execution_receipt, receipt_reference
from ...protocol.inquiry_journal import merged_inquiry_records, normalize_inquiry_record, read_inquiry_journal
from ...protocol.node_control import MAX_CONTROL_BYTES, validate_execution_report
from ...protocol.node_client import private_node_path, publish_node_artifact
from .interruption import execution_redactor, interrupted_report
from .ledger import Attempt, require_archive


_MAX_ARCHIVE_INPUT_BYTES = 1024**4
_SUBMISSION = "archive-members.json"


def fact_path(root: Path, reference: dict) -> Path:
    return private_node_path(root, reference["path"])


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


def attempt_material(root, key):
    try:
        return decode_strict_json(read_bytes(key.directory(root) / "files" / "execution-input.json"))
    except FileNotFoundError:
        return None  # Model-free or proven not to have launched.


def committed_inquiry(root, key, inquiry_id):
    material = attempt_material(root, key)
    if material is None or (turn := material["claim"].get("turn")) is None:
        return None
    evidence = Path(material["stateDir"]) / "attempts" / key.task_id / key.attempt_id / "inquiry.results.jsonl"
    journal = read_inquiry_journal(key.fact() | {"turnId": turn["turnId"]}, evidence)
    record = merged_inquiry_records(journal["records"]).get(inquiry_id)
    if record is None or not isinstance(record.get("questionSha256"), str):
        return None
    normalized = normalize_inquiry_record(record)
    if normalized is None:
        return None
    return {"questionSha256": record["questionSha256"], "state": normalized["state"],
            "delivery": normalized.get("delivery"), "answer": normalized.get("answer")}


def attempt_session(root, key, result):
    session_id = result.get("sessionId")
    if session_id is None and isinstance(result.get("nativeSession"), dict):
        session_id = result["nativeSession"].get("sessionId")
    if session_id is None:
        return None
    if not isinstance(session_id, str) or not session_id or len(session_id.encode()) > 4096 or "\0" in session_id:
        raise BoardError("NODE_SESSION_INVALID", "Execution reported an invalid native session identity")
    material = attempt_material(root, key)
    if material is not None:
        from ...protocol.harness_names import HARNESS_NAMES

        harness = private_adapter(material["claim"])
        if harness in HARNESS_NAMES:
            return harness, session_id
    raise BoardError("NODE_SESSION_UNBOUND", "Native session does not belong to a harness attempt")


def stage_execution_artifacts(material, directory, binding, report, *, redactor=None):
    """Bind the attempt's ordinary evidence and sealed output to its receipt."""
    from ...protocol.workspace_manifest import read_record_reference

    state = Path(material["stateDir"])
    remote = material.get("remote")
    if remote and redactor is None:
        files = Attempt.from_fact(binding).directory(state.parent.parent) / "files"
        redactor = execution_redactor(material, files)
    task_id, attempt_id = binding['taskId'], binding['attemptId']
    evidence = state / 'attempts' / task_id / attempt_id
    private = attempt_root(state, private_adapter(material["claim"]), task_id, attempt_id)
    paths = {evidence / name for name in ('turn-output.json', 'inquiry.results.jsonl',
                                         'execution.stdout.log', 'execution.stderr.log')}
    record_path = material.get("sessionRecordPath")
    if record_path is not None:
        record = Path(record_path)
        if record.is_relative_to(state / "sessions") and record.name == attempt_id + ".jsonl":
            paths.add(record)
    ordinary = [*(report.get('logPaths') or {}).values(),
                *(item['location'] for item in report.get('artifacts', ()))]
    for location in ordinary:
        if not isinstance(location, str):
            continue
        if remote:
            wire = PurePosixPath(location)
            if not wire.parts or wire.parts[0] != "board" or len(wire.parts) < 2:
                continue
            path = private_node_path(state, PurePosixPath(*wire.parts[1:]).as_posix())
        else:
            path = Path(location)
        if ((path.is_relative_to(evidence) or path.is_relative_to(private))
                and path.name not in _CREDENTIAL_FILES and path.name != RECEIPT):
            paths.add(path)
    result = report.get('result') or {}
    portable = set()
    for name in ('workspaceSeal', 'partialWorkspaceSeal'):
        if name not in result:
            continue
        reference = result[name]
        if material.get("remote") and reference.get("kind") == "portable-git-seal.v1":
            from .workspace import portable_members

            portable.update(portable_members(state, material["executionWorkspace"]["workspaceId"], task_id, attempt_id,
                                             partial=name == "partialWorkspaceSeal"))
            continue
        try:
            record = read_record_reference(state, reference)
        except BoardError:
            continue  # The Blackboard validates the original report at import.
        if record['taskId'] == task_id and record['attemptId'] == attempt_id:
            path = fact_path(state, reference['recordFile'])
            paths.update({path, path.with_suffix('.patch'), *path.parent.glob('cumulative-*.patch')})
    staged = []
    for source, name in sorted(portable):
        with open_read(source) as stream:
            saved = publish_node_artifact(stream, directory / name)
        staged.append((Path(saved["path"]), {"path": name, "sha256": saved["sha256"], "source": name}))
    for source in sorted(paths):
        relative = source.relative_to(state)
        try:
            with open_read(fact_path(state, {'path': str(relative)})) as stream:
                wire_path = PurePosixPath('board', *relative.parts).as_posix()
                if redactor is not None and source.name in ("execution.stdout.log", "execution.stderr.log"):
                    with TemporaryFile(dir=native_path(directory)) as clean:
                        for line in stream:
                            clean.write(redactor.redact_text(line.decode("utf-8", errors="replace")).encode())
                        clean.seek(0)
                        saved = publish_node_artifact(clean, directory / wire_path)
                else:
                    saved = publish_node_artifact(stream, directory / wire_path)
                staged.append((Path(saved['path']), {"path": wire_path, "sha256": saved['sha256'],
                                                     "source": wire_path if remote else str(source)}))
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
    def __init__(self, root, ledger, *, board_state=None):
        self.root = root
        self.ledger = ledger
        self.board_state = board_state
        self._locks = [Lock() for _ in range(64)]

    def recover(self):
        # The lifetime lock is held and the sink is still unpublished.
        for staging in native_path(self.root).glob("attempts/*/.archive-*"):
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
        source = key.directory(self.root) / "files"
        if fact_path(source, receipt) != source / RECEIPT:
            raise BoardError("NODE_RECEIPT_PATH", "Execution result does not name the fixed receipt")
        self._publish(key, row, receipt, artifacts, "normal")

    def _publish(self, key, row, receipt, artifacts, kind, *, prepared_receipt=None):
        directory = key.directory(self.root)
        source = directory / "files"
        receipt_digest = receipt["sha256"]
        with self._lock(key):
            if self._already_archived(key, receipt_digest, kind):
                return
            if kind == "normal":
                artifacts = self._bind_members(source, receipt_digest, artifacts)
        raw_receipt = prepared_receipt
        if raw_receipt is None:
            raw_receipt = read_execution_receipt(source, binding=key.fact(), sha256=receipt_digest)
        if raw_receipt is None:
            raise BoardError("RECEIPT_MISSING", "Execution result receipt is missing")
        report = raw_receipt["report"]
        if prepared_receipt is None:
            validate_execution_report(report)
        result = report.get("result")
        session = attempt_session(self.root, key, result) if isinstance(result, dict) else None
        material = attempt_material(self.root, key)
        staging = make_temporary_dir(prefix=".archive-", directory=directory)
        try:
            inputs = [(fact_path(source, receipt), {"path": RECEIPT, "sha256": receipt_digest})]
            for reference in artifacts:
                path = fact_path(source, reference)
                if path.name in _CREDENTIAL_FILES or path.name in {_SUBMISSION, "remote-harness-paths.json"}:
                    raise BoardError("NODE_ARCHIVE_PATH", "Execution credential cannot be archived")
                inputs.append((path, {"path": path.relative_to(source).as_posix(),
                                      "sha256": reference["sha256"],
                                      "source": (path.relative_to(source).as_posix() if self.board_state is None
                                                 else str(path))}))
            if material is not None:
                redactor = execution_redactor(material, source) if material.get("remote") else None
                inputs.extend(stage_execution_artifacts(material, staging, key.fact(), report, redactor=redactor))
            paths = {fact["path"] for _, fact in inputs}
            if len(paths) != len(inputs) or len(inputs) > 1025:
                raise BoardError("NODE_ARCHIVE_FORMAT", "Execution archive has duplicate or too many members")
            for index, (_, fact) in enumerate(inputs):
                fact["entry"] = "receipt" if index == 0 else f"artifacts/{index}"
            manifest = {"version": 2, "attempt": key.fact(), "requestSha256": row["request_sha256"],
                        "archiveKind": kind, "files": [entry for _, entry in inputs]}
            manifest_bytes = canonical_json(manifest).encode()
            if len(manifest_bytes) > MAX_CONTROL_BYTES:
                raise BoardError("NODE_ARCHIVE_FORMAT", "Archive manifest exceeds the byte limit")
            published = staging / "published"
            ensure_private_dir(published)
            archive_path = published / "result.tar"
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
            ready = {"attempt": key.fact(), "resultSha256": hashlib.sha256(manifest_bytes).hexdigest(),
                     "receiptSha256": receipt_digest, "archiveSha256": digest, "archiveBytes": archive_size,
                     "archiveKind": kind, "session": session}
            publish_bytes(published / "archive.ready", canonical_json(ready).encode(), immutable=True)
            with self._lock(key):
                if self._already_archived(key, receipt_digest, kind):
                    return
                os.rename(native_path(published), native_path(self._path(key)))
                sync_directory(directory)
                self.ledger.record_archive(key, ready)
        finally:
            if native_path(staging).exists():
                shutil.rmtree(native_path(staging))

    @staticmethod
    def _bind_members(source, receipt_sha256, artifacts):
        path = source / _SUBMISSION
        try:
            saved = decode_strict_json(read_bytes(path))
        except FileNotFoundError:
            saved = {"receiptSha256": receipt_sha256, "artifacts": artifacts or []}
            fsync_json(path, saved, immutable=True)
        if (saved["receiptSha256"] != receipt_sha256
                or artifacts is not None and saved["artifacts"] != artifacts):
            raise BoardError("NODE_RESULT_CONFLICT", "Result submission differs from the fixed archive inputs")
        return saved["artifacts"]

    def _already_archived(self, key, receipt_digest, kind):
        row = self.ledger.get(key)
        if row["archive_sha256"] is None and self._recheck_ready(key) is not None:
            row = self.ledger.get(key)
        if row["archive_sha256"] is not None:
            if kind == "interrupted" and row["archive_kind"] == "normal":
                return True
            if (receipt_digest, kind) != (row["receipt_sha256"], row["archive_kind"]):
                raise BoardError("NODE_RESULT_CONFLICT", "An immutable result is already archived")
            return True
        if row["stopped"] and row["status"] != "sealing":
            raise BoardError("ATTEMPT_STOPPED", "Execution already stopped without an archive")
        return False

    def observe_stop(self, key, reason, exit_code):
        with self._lock(key):
            # The process may have published since the observer entered its
            # OS scan. Read the marker anew, then settle from current SQL facts.
            self._recheck_ready(key)
            self.ledger.record_stop(key, reason, exit_code)

    def finish_sealing(self, key):
        row = self.ledger.get(key)
        if row["status"] != "sealing":
            return
        source = key.directory(self.root) / "files"
        with self._lock(key):
            if self._recheck_ready(key) is not None:
                return
            # At this point there is a durable stop. No process can now create
            # or change the fixed normal receipt. A pending sink call may still
            # finish publishing it, using the very same receipt identity.
            normal_present = native_path(source / RECEIPT).is_file()
        if normal_present:
            normal = receipt_reference(source)
            try:
                candidate = read_execution_receipt(source, binding=key.fact(), sha256=normal["sha256"])
                validate_execution_report(candidate["report"])
            except (ValueError, BoardError) as error:
                if isinstance(error, BoardError) and error.code != "INVALID_ARGUMENT":
                    raise
                # An ill-formed receipt cannot carry a result. Keep those
                # original bytes while publishing a separate interrupted receipt.
            else:
                self._publish(key, row, normal, None, "normal", prepared_receipt=candidate)
                return
        ensure_private_dir(source)
        path = source / "interrupted-receipt.json"
        try:
            raw = read_bytes(path)
            interrupted = decode_strict_json(raw)
            reference = {"path": str(path), "sha256": hashlib.sha256(raw).hexdigest()}
        except FileNotFoundError:
            report = interrupted_report(key, row, attempt_material(self.root, key), files=source)
            interrupted = {"version": 2, "taskId": key.task_id, "attemptId": key.attempt_id,
                           "generation": key.generation, "report": report,
                           "createdAt": datetime.now(timezone.utc).isoformat()}
            fsync_json(path, interrupted, immutable=True)
            reference = {"path": str(path), "sha256": hashlib.sha256(read_bytes(path)).hexdigest()}
        self._publish(key, row, reference, [], "interrupted", prepared_receipt=interrupted)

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
            if self.board_state is None:
                # A shared node copied the attempt's logs and outputs into the
                # archive the Board already imported; its own copy is now spent.
                attempt = private_node_path(
                    self.root, f"boards/{key.board_id}/attempts/{key.task_id}/{key.attempt_id}")
                remove_tree(attempt)
                tasks = native_path(attempt.parent)
                try:
                    tasks.rmdir()
                except OSError as error:
                    if error.errno not in (errno.ENOENT, errno.ENOTEMPTY, errno.EEXIST):
                        raise
            sync_directory(path.parent)
            self.ledger.finish_cleanup(key)
        return {"accepted": True, "status": "cleaned", "alreadyCleaned": False}
