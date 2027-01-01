"""Own one process per admitted execution and settle only on stop evidence."""
from contextlib import ExitStack
from concurrent.futures import ThreadPoolExecutor
import json
import logging
import math
import os
from pathlib import Path
import signal
import subprocess
import sys
import threading
import time
import tarfile
import uuid

from c_two.error import CCBaseError

from ...errors import BoardError
from ...json_codec import canonical_json, decode_strict_json
from ...paths import native_path
from ...private_dirs import ensure_private_dir, open_lock_fd, open_regular_fd
from ...private_files import publish_bytes, read_bytes
from ...protocol import process_identity as identities
from ...protocol.execution import BUDGET, LIVE, cleanup_execution_endpoint, fsync_json, read_execution_endpoint
from ...protocol.run_identity import RunIdentity
from ...install.entrypoints import ENTRY_MODULES
from ...protocol.node_control import MAX_CONTROL_BYTES, decode_startup
from ...protocol.owned_process import owned_popen, transfer_job_to_child, WindowsCommandLineTooLong, WorkingDirectoryRejected
from ...protocol.process_handle import ProcessHandle
from .archive import attempt_session, read_fact
from .ledger import Attempt


_LOG = logging.getLogger(__name__)
_STOPPED = {"identity-absent", "boot-changed", "job-empty"}


def read_marker(directory: Path, key: Attempt):
    try:
        value = decode_strict_json(read_bytes(directory / "spawn.marker"))
    except FileNotFoundError:
        return None
    if value["attempt"] != key.fact():
        raise BoardError("NODE_IDENTITY_CONFLICT", "Spawn marker belongs to a different attempt")
    return identities.validate_process_identity(value["processIdentity"])


class Supervisor:
    def __init__(self, root, ledger, archives, draining, *, board_state=None, local_board_id=None, fetch_input=None, wake=lambda: None, managed=None):
        self.root = root
        self.ledger = ledger
        self.archives = archives
        self.draining = draining
        self.board_state = board_state
        self.local_board_id = local_board_id
        self.fetch_input = fetch_input
        self.managed = managed
        self.wake = wake
        self._files = ThreadPoolExecutor(max_workers=min(4, ledger.capacity), thread_name_prefix="node-files")
        self._file_jobs = {}
        self._retry_at = {}
        self._input_cancels = {}
        self.handles = {}
        self.members = {}
        self.source = identities._SystemSource()
        self.stop_sent = {}

    def tick(self):
        rows = self.ledger.unsettled()
        working = {Attempt.from_row(row) for row in rows}
        for job, future in list(self._file_jobs.items()):
            if job[0] not in working and future.done():
                del self._file_jobs[job]
                self._retry_at.pop(job, None)
                if job[1] == "input":
                    self._input_cancels.pop(job[0], None)
        for row in rows:
            key = Attempt.from_row(row)
            if row["status"] == "sealing":
                self._file_job(key, "seal", self.archives.finish_sealing, key)
            if row["stopped"]:
                continue
            self._advance(key, row)

    def close(self):
        for cancel in self._input_cancels.values():
            cancel.set()
        self._files.shutdown(cancel_futures=True)

    def _file_job(self, key, operation, fn, *args):
        job = (key, operation)
        future = self._file_jobs.get(job)
        if future is None:
            if time.monotonic() >= self._retry_at.get(job, 0):
                future = self._files.submit(fn, *args)
                self._file_jobs[job] = future
                future.add_done_callback(lambda _: self.wake())
            return False
        if not future.done():
            return False
        del self._file_jobs[job]
        try:
            future.result()
        except (BoardError, CCBaseError, OSError, ValueError) as error:
            _LOG.warning("Execution %s %s is pending: %s", key.attempt_id, operation, error)
            self._retry_at[job] = time.monotonic() + 1
            return False
        self._retry_at.pop(job, None)
        return True

    def _advance(self, key, row):
        directory = key.directory(self.root)
        intent = directory / "spawn.intent"
        if not native_path(intent).exists():
            if row["cancel_requested"]:
                cancel = self._input_cancels.get(key)
                if cancel is not None:
                    cancel.set()
                future = self._file_jobs.get((key, "input"))
                if future is not None and not (future.cancel() or future.done()):
                    return
                self._file_jobs.pop((key, "input"), None)
                self._retry_at.pop((key, "input"), None)
                self._input_cancels.pop(key, None)
                self.archives.observe_stop(key, "spawn-not-started", None)
            elif not self.draining.is_set():
                self._spawn(key, self.ledger.get(key))
            return
        identity = read_marker(directory, key)
        if identity is None:
            if os.name == "nt":
                # The marker is fsynced before the suspended child resumes into
                # its Job. A Job that is gone or empty proves no execution ever
                # resumed or survived the Node's death; anything else stays unknown.
                if self._windows_spawn_ended(directory):
                    self.archives.observe_stop(key, "spawn-unpublished", None)
                else:
                    self.ledger.set_probe(key, True)
                return
            try:
                gate = open_lock_fd(directory / "spawn.lock", blocking=False, create=False)
            except BlockingIOError:
                return
            try:
                # The fork inherited the gate. Once we can take it, the
                # launcher has either written its marker or exited before exec.
                identity = read_marker(directory, key)
            finally:
                os.close(gate)
            if identity is None:
                handle = self.handles.pop(key, None)
                code = handle.process.wait() if handle else None
                self.archives.observe_stop(key, "spawn-unpublished", code)
                return

        self.ledger.mark_running(key)
        exit_code, observed = self._observe(key, identity)
        if exit_code is not None and observed not in _STOPPED:
            # The creating handle can see an exited root and surviving native
            # descendants at once. Stop the proved orphans before asking that
            # same handle to confirm the complete ownership boundary again.
            if identity["jobName"] is not None:
                identities.kill_verified_process_session(identity, source=self.source)
            elif observed == "alive":
                handle = self.handles.get(key)
                members = handle._members if handle is not None else self.members.get(key)
                identities.kill_verified_process_session(identity, source=self.source, members=members)
                self._native_stopped(key, identity, "identity-absent", self.ledger.get(key))
            else:
                self.ledger.set_probe(key, True)
                return
            exit_code, observed = self._observe(key, identity)
        if observed in _STOPPED:
            # Confirmation may have arrived during the scan. Use its latest
            # durable value before deciding whether native children are covered.
            latest = self.ledger.get(key)
            if self._native_stopped(key, identity, observed, latest):
                self.archives.observe_stop(key, observed, exit_code)
                self.handles.pop(key, None)
                self.members.pop(key, None)
                self.stop_sent.pop(key, None)
                native_path(directory / "execution.json").unlink(missing_ok=True)
                if native_path(directory / "files" / LIVE).exists():
                    try:
                        cleanup_execution_endpoint(directory / "files", identity, state_dir=self.attempt_state(key),
                                                   stopped_evidence=observed)
                    except (BoardError, OSError, ValueError) as error:
                        _LOG.warning("Live endpoint cleanup for %s failed: %s", key.attempt_id, error)
                return
            observed = "unknown"

        self.ledger.set_probe(key, observed == "unknown")
        if exit_code is not None and identity["jobName"] is None and observed == "unknown":
            return
        if not row["cancel_requested"]:
            launch = json.loads(read_bytes(intent))
            now = time.monotonic()
            try:
                budget = self._budget(key, directory / "files", launch["budgetAt"])
            except (OSError, ValueError, BoardError) as error:
                _LOG.warning("Execution budget for %s is invalid or unreadable: %s", key.attempt_id, error)
                budget = launch["budgetAt"]
            if budget is not None and now >= budget:
                self.ledger.cancel(key, {"reason": "execution-budget", "stopInitiator": "deadline",
                                         "stopPurpose": "budget"}, default_grace=launch["graceSeconds"])
                row = self.ledger.get(key)
        if not row["cancel_requested"]:
            return
        now = time.monotonic()
        self._graceful_stop(key, identity, row)
        if now >= row["force_at"] and observed not in _STOPPED:
            self.ledger.record_force(key)
            handle = self.handles.get(key)
            members = handle._members if handle is not None else self.members.get(key)
            identities.kill_verified_process_session(identity, source=self.source, members=members)

    def _windows_spawn_ended(self, directory):
        """Prove a marker-less Windows spawn left no execution behind."""
        try:
            intent = decode_strict_json(read_bytes(directory / "spawn.intent"))
        except (OSError, ValueError, BoardError):
            return False
        job_name = intent.get("jobName") if isinstance(intent, dict) else None
        if not isinstance(job_name, str) or not job_name:
            return False
        try:
            with identities._SystemSource.open_job(job_name) as job:
                return job is None or job.active() == 0
        except OSError:
            return False

    @staticmethod
    def _budget(key, directory, fallback):
        try:
            fact = decode_strict_json(read_bytes(directory / BUDGET))
        except FileNotFoundError:
            return fallback
        binding = {name: key.fact()[name] for name in ("taskId", "attemptId", "generation")}
        if (fact["binding"] != binding or type(fact["deadline"]) not in (int, float)
                or not math.isfinite(fact["deadline"])):
            raise BoardError("NODE_BUDGET_INVALID", "Execution budget is invalid or belongs to another attempt")
        return fact["deadline"]

    def live_endpoint(self, key):
        directory = key.directory(self.root)
        try:
            descriptor = decode_strict_json(read_bytes(directory / "files" / LIVE))
        except FileNotFoundError:
            return None
        identity = RunIdentity.from_payload(descriptor["identity"])
        if (identity.task_id, identity.attempt_id, identity.generation, identity.invocation_id) != (
                key.task_id, key.attempt_id, key.generation, "execution"):
            raise BoardError("NODE_LIVE_BINDING", "Live endpoint belongs to a different execution")
        domain = self.attempt_state(key)
        return read_execution_endpoint(directory / "files", identity, state_dir=domain,
                                       process_identity=read_marker(directory, key))

    def _graceful_stop(self, key, identity, row):
        command = (row["force_at"], row["force"])
        if self.stop_sent.get(key) == command:
            return
        initiator = "pause" if row["stop_purpose"] == "pause" else row["stop_initiator"] or "unknown"
        try:
            client = self.live_endpoint(key)
            if client is not None:
                try:
                    client.stop(initiator=initiator, grace_deadline=None if row["force"] else row["force_at"],
                                force=bool(row["force"]))
                finally:
                    client.close()
                self.stop_sent[key] = command
                return
        except (BoardError, OSError, ValueError):
            pass  # The verified root can still receive a cooperative POSIX signal.
        if ("executionInput" in json.loads(row["launch"]) and identity["jobName"] is None
                and identities.inspect_process_identity(identity, source=self.source) == "alive"):
            try:
                os.kill(identity["pid"], signal.SIGTERM)
            except ProcessLookupError:
                return
            self.stop_sent[key] = command

    def _observe(self, key, identity):
        handle = self.handles.get(key)
        if handle is not None:
            code, observed = handle.observe()
            if observed == "gone":
                return code, "job-empty" if handle.job is not None else "identity-absent"
            return code, observed
        if identity["jobName"] is None and key not in self.members:
            self.members[key] = identities._posix_members(identity, self.source)
        return None, identities.inspect_process_identity(identity, source=self.source, members=self.members.get(key))

    def _native_stopped(self, key, identity, observed, row):
        if observed in {"boot-changed", "job-empty"} or identity["jobName"] is not None:
            return True
        if not json.loads(row["progress"]).get("identityConfirmed"):
            return True
        binding = {name: value for name, value in key.fact().items() if name in {"taskId", "attemptId", "generation"}}
        journal = identities.read_native_process_journal(
            identities.native_process_journal_path(key.directory(self.root) / "files", identity), binding)
        if journal is None:
            return False
        facts = [identities.stop_orphan_process(native) for native in journal["identities"]]
        return not journal["pending"] and all(
            fact in {"identity-absent", "boot-changed", "orphan-stopped"} for fact in facts)

    def _spawn(self, key, row):
        directory = ensure_private_dir(key.directory(self.root))
        files = ensure_private_dir(directory / "files")
        launch = json.loads(row["launch"])
        inbox = self.root / "inbox" / key.board_id
        isolated = ("HMB_NODE_", "HMB_AGENT_CREDENTIAL", "C2_", "C4_")
        production = "executionInput" in launch
        environment = {name: value for name, value in os.environ.items()
                       if not name.upper().startswith(isolated if production else ("HMB_", "C2_", "C4_"))}
        try:
            if "startupFile" in launch:
                launch = decode_startup(read_fact(inbox, launch["startupFile"])) | launch
            if production:
                startup_path = files / "execution-input.json"
                if (key, "input") in self._file_jobs or not native_path(startup_path).exists():
                    download = directory / "input.download"
                    # Fetch, prepare and publish run as one background file job:
                    # a slow bundle unbundle must never keep this tick from
                    # observing stops or cancelling other attempts.
                    cancel = self._input_cancels.setdefault(key, threading.Event())
                    if not self._file_job(key, "input", self._prepare_launch_input, key,
                                          launch["executionInput"], download, startup_path, cancel):
                        return
                    self._input_cancels.pop(key, None)
                    if self.ledger.get(key)["stopped"]:
                        return
                launch["command"] = [sys.executable, "-m", ENTRY_MODULES['hey_my_buddy']['execution'],
                                     "--startup", str(startup_path)]
            if "envFile" in launch:
                extras = decode_strict_json(read_fact(inbox, launch["envFile"]))
                if not isinstance(extras, dict) or any(
                        not name or "=" in name or "\0" in name
                        or name.upper().startswith(("HMB_NODE_", "HMB_AGENT_CREDENTIAL", "C2_", "C4_"))
                        or not isinstance(value, str) or "\0" in value for name, value in extras.items()):
                    raise ValueError("invalid envFile environment")
                environment.update(extras)
            if production:
                environment["HMB_STATE_DIR"] = str(self.attempt_state(key))
        except (OSError, ValueError, KeyError, BoardError, tarfile.TarError) as error:
            _LOG.warning("Launch material for %s was refused: %s", key.attempt_id, error)
            self.archives.observe_stop(key, "launch-material-invalid", None)
            return
        if self.ledger.get(key)["cancel_requested"]:
            self.archives.observe_stop(key, "spawn-not-started", None)
            return
        job_name = f"Local\\HeyMyBuddy-{uuid.uuid4()}" if os.name == "nt" else None
        # Children get only their attempt credential and a path to the private
        # sink's rendezvous file. That file is replaced on every Node restart.
        credential = directory / "execution.json"
        fsync_json(credential, {"attempt": key.fact(), "token": row["token"],
                                "endpointFile": str(self.root / "sink.json"), "directory": str(files),
                                "jobName": job_name})
        environment["HMB_NODE_EXECUTION"] = str(credential)
        argv = launch["command"]
        with ExitStack() as resources:
            if os.name != "nt":
                # The gate is inherited spawn evidence, not a state lock.
                # No control request waits on it.
                gate = open_lock_fd(directory / "spawn.lock")
                resources.callback(os.close, gate)
                startup = directory / "launch.json"
                fsync_json(startup, {"attempt": key.fact(), "command": argv})
                argv = [sys.executable, "-m", "hey_my_buddy.buddy.node.launch", str(startup), str(gate)]
                ownership = {"start_new_session": True, "pass_fds": (gate,)}
            else:
                ownership = {"job_name": job_name, "defer_resume": True}
            # A crash before intent may leave the log files created but no
            # process. Reopen those empty files on safe admission recovery.
            logs = []
            log_directory = (ensure_private_dir(self.attempt_state(key) / "attempts" / key.task_id / key.attempt_id)
                             if production else directory)
            for name in ("stdout", "stderr"):
                descriptor = open_regular_fd(log_directory / f"execution.{name}.log",
                                             os.O_WRONLY | os.O_CREAT | os.O_APPEND)
                resources.callback(os.close, descriptor)
                logs.append(descriptor)
            stdout, stderr = logs
            if self.ledger.get(key)["cancel_requested"] or self.draining.is_set():
                return
            budget = launch.get("budgetSeconds")
            fsync_json(directory / "spawn.intent", {"attempt": key.fact(), "jobName": job_name,
                       "budgetAt": None if budget is None else time.monotonic() + budget,
                       "graceSeconds": launch.get("graceSeconds", 5.0)}, immutable=True)
            try:
                process = owned_popen(argv, cwd=launch.get("cwd", str(self.attempt_state(key) if production else self.root)),
                                      env=environment, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr, **ownership)
            except (OSError, WorkingDirectoryRejected, WindowsCommandLineTooLong) as error:
                evidence = getattr(error, "owned_popen_evidence", None)
                if evidence is not None and not evidence.shutdown_confirmed:
                    raise
                _LOG.warning("Execution %s could not start: %s", key.attempt_id, error)
                self.archives.observe_stop(key, "spawn-failed", evidence.exit_code if evidence else None)
                return
            try:
                handle = ProcessHandle(process, log_paths={}, stop_channel="protocol")
            except BaseException as error:
                evidence = getattr(error, "owned_popen_evidence", None)
                if evidence is not None and evidence.shutdown_confirmed:
                    _LOG.warning("Execution %s failed during handle setup: %s", key.attempt_id, error)
                    self.archives.observe_stop(key, "spawn-failed", evidence.exit_code)
                    return
                self.ledger.set_probe(key, True)
                raise
            self.handles[key] = handle
            if job_name is not None:
                try:
                    identity = identities.capture_process_identity(handle)
                    fsync_json(directory / "spawn.marker", {"attempt": key.fact(), "processIdentity": identity},
                               immutable=True)
                    transfer_job_to_child(process, handle.job)
                except Exception as error:
                    self.handles.pop(key, None)
                    try:
                        stopped, _ = handle.terminate(grace_seconds=0)
                    except Exception:
                        stopped = False
                    if stopped:
                        _LOG.warning("Execution %s failed before Windows Job handoff: %s", key.attempt_id, error)
                        self.archives.observe_stop(key, "spawn-failed", process.returncode)
                        return
                    self.ledger.set_probe(key, True)
                    raise

    def _prepare_launch_input(self, key, reference, download, startup_path, cancel):
        """Fetch, materialize and publish one launch input on a background thread.

        Transport failures on the fetch itself stay transient and are retried by
        the file job; unusable launch material settles the attempt for good.
        """
        self.fetch_input(key, reference, download, cancelled=cancel.is_set)
        try:
            material = self._prepare_input(key, download)
            spec = material["claim"]["task"]["spec"]
            harness = spec.get("adapter")
            model = spec.get("model")
            self.ledger.record_display(
                key, harness if isinstance(harness, str) and len(harness) <= 128 else None,
                model if isinstance(model, str) and len(model) <= 256 else None,
            )
            publish_bytes(startup_path, canonical_json(material).encode(), immutable=True)
            native_path(download).unlink(missing_ok=True)
        except (OSError, ValueError, KeyError, BoardError, tarfile.TarError) as error:
            _LOG.warning("Launch material for %s was refused: %s", key.attempt_id, error)
            self.archives.observe_stop(key, "launch-material-invalid", None)

    def is_local_board(self, board_id):
        return self.local_board_id is not None and board_id == self.local_board_id

    def attempt_state(self, key):
        return self.board_state if self.is_local_board(key.board_id) else self.root / "boards" / key.board_id

    def _prepare_input(self, key, download):
        state = self.attempt_state(key)
        if not self.is_local_board(key.board_id):
            from .workspace import prepare_input

            return prepare_input(key, state, download, self.managed, self.ledger.get(key)["workspace_id"])
        with native_path(download).open("rb") as stream:
            raw = stream.read(8 * MAX_CONTROL_BYTES + 1)
        if len(raw) > 8 * MAX_CONTROL_BYTES:
            raise BoardError("NODE_INPUT_TOO_LARGE", "Execution launch JSON exceeds its bound")
        material = decode_strict_json(raw)
        if (not isinstance(material, dict) or not isinstance(material.get("stateDir"), str)
                or material.get("binding") != key.fact() or Path(material["stateDir"]) != state):
            raise ValueError("local launch input belongs to a different attempt or state root")
        material["remote"] = False
        return material

    def submit_progress(self, key, fact):
        directory = key.directory(self.root)
        values = {name: value for name, value in fact.items() if name not in key.fact()}
        if "processIdentity" in values:
            raw = read_fact(directory / "files", values["processIdentity"], limit=16384)
            reported = identities.validate_process_identity(decode_strict_json(raw))
            identity = read_marker(directory, key)
            if reported != identity and (identity is None or reported["jobName"] is None
                    or reported["jobName"] != identity["jobName"]
                    or not identities.verify_job_member(reported, identity["jobName"])):
                raise BoardError("NODE_IDENTITY_CONFLICT", "Execution identity does not belong to its spawn")
            values["processIdentity"] = identity
        elif values.get("identityConfirmed"):
            raise BoardError("NODE_IDENTITY_UNCONFIRMED", "Identity confirmation requires process evidence")
        if "progress" in values:
            raw = read_fact(directory / "files", values["progress"], limit=MAX_CONTROL_BYTES // 2)
            progress = decode_strict_json(raw)
            if not isinstance(progress, dict):
                raise BoardError("NODE_PROGRESS_INVALID", "Execution progress must be an object")
            values["progress"] = progress
        self.ledger.progress(key, values, session=attempt_session(self.root, key, values.get("progress", {})))
