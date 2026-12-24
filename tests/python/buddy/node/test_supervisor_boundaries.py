"""Execution Node evidence for native shutdown and Windows Job membership."""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
import unittest
from unittest.mock import Mock, call, patch
import uuid

from hey_my_buddy.buddy.node.archive import publish_fact
from hey_my_buddy.buddy.node.ledger import Attempt, Ledger
from hey_my_buddy.buddy.node.supervisor import Supervisor
from hey_my_buddy.errors import BoardError
from hey_my_buddy.json_codec import canonical_json, decode_strict_json
from hey_my_buddy.private_dirs import ensure_private_dir
from hey_my_buddy.protocol import process_identity as processes
from hey_my_buddy.protocol.execution import fsync_json
from hey_my_buddy.protocol.node_client import attempt_directory, publish_node_artifact


POSIX_ROOT = {"bootId": "linux:00000000-0000-4000-8000-000000000001",
              "pid": 100, "startedAt": 1000, "jobName": None}
NATIVE_PROCESSES = [POSIX_ROOT | {"pid": pid, "startedAt": 2000} for pid in (201, 202, 203)]
WINDOWS_ROOT = {"pid": 300, "startedAt": 1339247086400000000,
                "jobName": "Local\\HeyMyBuddy-00000000-0000-4000-8000-000000000001"}
WINDOWS_CHILD = WINDOWS_ROOT | {"pid": 301, "startedAt": 1339247086400000001}
IDENTITY_CONFIRMED = {"progress": '{"identityConfirmed":true}'}


class SupervisorBoundaryTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory(dir=os.environ["HMB_CHECKS_TMPDIR"]))).resolve()
        self.root = root
        self.key = Attempt(*(str(uuid.UUID(int=value)) for value in range(1, 5)), generation=1)
        self.directory = self.key.directory(root)
        self.files = ensure_private_dir(self.directory / "files")
        self.ledger = Ledger(root / "ledger.sqlite3", self.key.node_id, capacity=4)
        self.addCleanup(self.ledger.close)
        self.draining = Event()
        self.supervisor = Supervisor(root, self.ledger, None, self.draining)
        self.addCleanup(self.supervisor.close)

    def write_journal(self, root_identity, *, identities, pending):
        binding = {"taskId": self.key.task_id, "attemptId": self.key.attempt_id, "generation": self.key.generation}
        path = processes.native_process_journal_path(self.files, root_identity)
        fsync_json(path, {"binding": binding, "identities": identities, "pending": pending})

    def test_idle_tick_keeps_ledger_wal_open_until_close(self):
        wal = self.ledger.path.with_name(self.ledger.path.name + "-wal")
        self.supervisor.tick()
        self.assertEqual(self.ledger.sequence(), 0)
        self.assertTrue(wal.is_file())
        self.ledger.close()
        self.assertFalse(wal.exists())

    def test_missing_posix_journal_leaves_native_shutdown_unconfirmed(self):
        with patch.object(processes, "stop_orphan_process") as stop:
            self.assertFalse(self.supervisor._native_stopped(
                self.key, POSIX_ROOT, "identity-absent", IDENTITY_CONFIRMED))
        stop.assert_not_called()

    def test_pending_posix_journal_stops_recorded_processes_but_leaves_shutdown_unconfirmed(self):
        self.write_journal(POSIX_ROOT, identities=NATIVE_PROCESSES, pending=["a" * 32])
        with patch.object(processes, "stop_orphan_process", return_value="orphan-stopped") as stop:
            self.assertFalse(self.supervisor._native_stopped(
                self.key, POSIX_ROOT, "identity-absent", IDENTITY_CONFIRMED))
        self.assertEqual(stop.call_args_list, [call(identity) for identity in NATIVE_PROCESSES])

    def test_complete_posix_journal_requires_stop_evidence_for_every_recorded_process(self):
        self.write_journal(POSIX_ROOT, identities=NATIVE_PROCESSES, pending=[])
        for results, stopped in (
            (("identity-absent", "boot-changed", "orphan-stopped"), True),
            (("unknown", "boot-changed", "orphan-stopped"), False),
        ):
            with self.subTest(results=results), patch.object(processes, "stop_orphan_process",
                                                            side_effect=results) as stop:
                self.assertIs(self.supervisor._native_stopped(
                    self.key, POSIX_ROOT, "identity-absent", IDENTITY_CONFIRMED), stopped)
                self.assertEqual(stop.call_args_list, [call(identity) for identity in NATIVE_PROCESSES])

    def test_windows_job_stop_evidence_covers_missing_pending_and_empty_journals(self):
        for root, observed in ((POSIX_ROOT, "job-empty"), (WINDOWS_ROOT, "identity-absent")):
            for state in ("missing", "pending", "empty"):
                with self.subTest(observed=observed, journal=state):
                    if state == "pending":
                        self.write_journal(root, identities=[WINDOWS_CHILD], pending=["a" * 32])
                    elif state == "empty":
                        self.write_journal(root, identities=[], pending=[])
                    with patch.object(processes, "stop_orphan_process") as stop, patch.object(
                        processes, "read_native_process_journal", wraps=processes.read_native_process_journal,
                    ) as read:
                        self.assertTrue(self.supervisor._native_stopped(self.key, root, observed, IDENTITY_CONFIRMED))
                    stop.assert_not_called()
                    read.assert_not_called()

    def begin_windows_progress(self):
        self.ledger.dispatch(self.key, self.key.fact() | {"requestSha256": "a" * 64}, draining=self.draining)
        fsync_json(self.directory / "spawn.marker", {"attempt": self.key.fact(), "processIdentity": WINDOWS_ROOT})

    def progress_report(self, name, identity):
        reference = publish_fact(self.files, name, canonical_json(identity).encode())
        return self.key.fact() | {"identityConfirmed": True, "processIdentity": reference}

    def test_verified_windows_job_child_confirms_spawn_marker_root(self):
        self.begin_windows_progress()
        report = self.progress_report("child.json", WINDOWS_CHILD)
        with patch.object(processes, "verify_job_member", return_value=True) as verify:
            self.supervisor.submit_progress(self.key, report)
        verify.assert_called_once_with(WINDOWS_CHILD, WINDOWS_ROOT["jobName"])
        progress = json.loads(self.ledger.get(self.key)["progress"])
        self.assertIs(progress["identityConfirmed"], True)
        self.assertEqual(progress["processIdentity"], WINDOWS_ROOT)

    def test_windows_progress_rejects_wrong_job_and_unverified_child(self):
        self.begin_windows_progress()
        different_job = WINDOWS_CHILD | {"jobName": "Local\\HeyMyBuddy-00000000-0000-4000-8000-000000000002"}
        for name, identity, membership in (("outside", WINDOWS_CHILD, False), ("wrong-job", different_job, True)):
            with self.subTest(name=name):
                report = self.progress_report(f"{name}.json", identity)
                with patch.object(processes, "verify_job_member", return_value=membership) as verify:
                    with self.assertRaises(BoardError) as caught:
                        self.supervisor.submit_progress(self.key, report)
                self.assertEqual(caught.exception.code, "NODE_IDENTITY_CONFLICT")
                if name == "outside":
                    verify.assert_called_once_with(identity, WINDOWS_ROOT["jobName"])
                else:
                    verify.assert_not_called()
                self.assertEqual(json.loads(self.ledger.get(self.key)["progress"]), {})

    def test_attempt_directory_is_compact_single_segment_unique_per_binding_field(self):
        root = Path("node-root")
        base = self.key.fact()
        primary = attempt_directory(root, base)
        self.assertEqual(primary.parent, root / "attempts")
        self.assertEqual(len(primary.name), 32)
        self.assertEqual(self.key.directory(root), primary)
        variants = [
            base | {"boardId": str(uuid.UUID(int=99))},
            base | {"nodeId": str(uuid.UUID(int=99))},
            base | {"taskId": str(uuid.UUID(int=99))},
            base | {"attemptId": str(uuid.UUID(int=99))},
            base | {"generation": 2},
        ]
        self.assertEqual(len({primary, *(attempt_directory(root, item) for item in variants)}), 6)

    def test_publish_node_artifact_closes_staging_file_before_unlinking_on_mismatch(self):
        from io import BytesIO
        from tempfile import NamedTemporaryFile

        opened = []
        closed_at_unlink = []
        real_named = NamedTemporaryFile
        real_unlink = Path.unlink

        def track_named(*args, **kwargs):
            handle = real_named(*args, **kwargs)
            opened.append(handle)
            return handle

        def check_unlink(path_self, *args, **kwargs):
            if opened and path_self.name == Path(opened[-1].name).name:
                closed_at_unlink.append(opened[-1].closed)
            return real_unlink(path_self, *args, **kwargs)

        destination = self.files / "mismatch.bin"
        with patch("hey_my_buddy.protocol.node_client.NamedTemporaryFile", side_effect=track_named), \
                patch.object(Path, "unlink", check_unlink):
            with self.assertRaises(BoardError) as caught:
                publish_node_artifact(BytesIO(b"hello"), destination, sha256="0" * 64)
        self.assertEqual(caught.exception.code, "NODE_FILE_MISMATCH")
        self.assertEqual(closed_at_unlink, [True])
        self.assertFalse(destination.exists())
        self.assertEqual(list(self.files.glob(".node-fact-*")), [])

    def test_corrupt_budget_file_does_not_crash_supervisor_or_block_cancellation(self):
        from hey_my_buddy.protocol.execution import BUDGET

        self.begin_windows_progress()
        fsync_json(self.directory / "spawn.intent", {
            "attempt": self.key.fact(), "jobName": WINDOWS_ROOT["jobName"],
            "budgetAt": None, "graceSeconds": 5.0,
        }, immutable=True)
        (self.files / BUDGET).write_text("{corrupt-json", encoding="utf-8")
        with patch.object(self.supervisor, "_observe", return_value=(None, "alive")), \
                patch.object(self.supervisor, "_graceful_stop") as graceful:
            self.supervisor.tick()
            graceful.assert_not_called()
            self.ledger.cancel(self.key, {"reason": "host-cancel", "stopInitiator": "host"}, default_grace=5.0)
            self.supervisor.tick()
            graceful.assert_called_once()

    def test_windows_post_popen_handoff_failure_reaps_child_and_observes_spawn_failed(self):
        from types import SimpleNamespace
        from unittest.mock import MagicMock
        import hey_my_buddy.buddy.node.supervisor as supervisor_mod

        archives = MagicMock()
        self.supervisor.archives = archives
        self.ledger.dispatch(self.key, self.key.fact() | {"requestSha256": "a" * 64, "command": ["echo"]},
                             draining=self.draining)
        fake_process = MagicMock(returncode=1)
        fake_handle = MagicMock(job=object())
        fake_handle.terminate.return_value = (True, None)
        fake_os = SimpleNamespace(name="nt", environ=os.environ, O_WRONLY=os.O_WRONLY,
                                  O_CREAT=os.O_CREAT, O_APPEND=os.O_APPEND, close=os.close)
        with patch.object(supervisor_mod, "os", fake_os), \
                patch.object(supervisor_mod, "owned_popen", return_value=fake_process), \
                patch.object(supervisor_mod, "ProcessHandle", return_value=fake_handle), \
                patch.object(processes, "capture_process_identity", return_value=WINDOWS_ROOT), \
                patch.object(supervisor_mod, "transfer_job_to_child", side_effect=OSError("handoff failed")):
            self.supervisor._spawn(self.key, self.ledger.get(self.key))
        fake_handle.terminate.assert_called_once_with(grace_seconds=0)
        archives.observe_stop.assert_called_once_with(self.key, "spawn-failed", 1)
        self.assertNotIn(self.key, self.supervisor.handles)

    def write_intent(self, key, job_name):
        self.ledger.dispatch(key, key.fact() | {"requestSha256": "b" * 64}, draining=self.draining)
        ensure_private_dir(key.directory(self.root))
        fsync_json(key.directory(self.root) / "spawn.intent", {
            "attempt": key.fact(), "jobName": job_name, "budgetAt": None, "graceSeconds": 5.0,
        }, immutable=True)

    def exited_posix_handle(self, *observations):
        self.write_intent(self.key, None)
        fsync_json(self.directory / "spawn.marker", {"attempt": self.key.fact(), "processIdentity": POSIX_ROOT})
        self.supervisor.source = Mock()
        self.supervisor.archives = Mock()
        handle = Mock(job=None, _members={201: 2000})
        handle.observe.side_effect = observations
        self.supervisor.handles[self.key] = handle
        return handle

    def test_exited_posix_root_stops_verified_members_and_archives(self):
        handle = self.exited_posix_handle((0, "alive"), (0, "gone"))
        with patch.object(processes, "kill_verified_process_session") as kill:
            self.supervisor.tick()
        kill.assert_called_once_with(POSIX_ROOT, source=self.supervisor.source, members=handle._members)
        self.supervisor.archives.observe_stop.assert_called_once_with(self.key, "identity-absent", 0)
        self.assertNotIn(self.key, self.supervisor.handles)

    def test_exited_posix_root_with_unknown_members_leaves_stop_unconfirmed(self):
        self.exited_posix_handle((0, "unknown"))
        self.ledger.cancel(self.key, {"reason": "host-stop", "stopInitiator": "host"}, default_grace=0)
        with patch.object(processes, "kill_verified_process_session") as kill, patch.object(
            self.supervisor, "_native_stopped",
        ) as native_stop:
            self.supervisor.tick()
        kill.assert_not_called()
        native_stop.assert_not_called()
        self.supervisor.archives.observe_stop.assert_not_called()
        row = self.ledger.get(self.key)
        self.assertTrue(row["probe_unknown"])
        self.assertFalse(row["stopped"])

    def test_windows_spawn_without_marker_settles_only_on_proved_job_absence(self):
        from contextlib import ExitStack, contextmanager
        from types import SimpleNamespace
        import hey_my_buddy.buddy.node.supervisor as supervisor_mod
        from hey_my_buddy.buddy.node.archive import Archives

        self.supervisor.archives = Archives(self.root, self.ledger)
        cases = {}
        for index, evidence in enumerate(("absent", "empty", "unknown")):
            key = Attempt(*(str(uuid.UUID(int=value)) for value in range(5 + 4 * index, 9 + 4 * index)), generation=1)
            job_name = f"Local\\HeyMyBuddy-00000000-0000-4000-8000-00000000000{index + 1}"
            self.write_intent(key, job_name)
            cases[evidence] = key, job_name

        @contextmanager
        def open_job(name):
            if name == cases["absent"][1]:
                yield None  # OpenJobObjectW: the Job name is gone.
            elif name == cases["empty"][1]:
                yield SimpleNamespace(active=lambda: 0)  # The Job survives empty.
            else:
                raise OSError("job inspection refused")

        with ExitStack() as stack:
            stack.enter_context(patch.object(supervisor_mod, "os", SimpleNamespace(name="nt")))
            if os.name == "nt":
                from hey_my_buddy.protocol.windows_process import WindowsAPI

                api = WindowsAPI()
                empty = api.create_job(cases["empty"][1])
                stack.callback(api.close, empty)
                real_open = processes._SystemSource.open_job

                @contextmanager
                def inspect(name):
                    if name == cases["unknown"][1]:
                        raise OSError("job inspection refused")
                    with real_open(name) as job:
                        yield job

                stack.enter_context(patch.object(processes._SystemSource, "open_job", inspect))
            else:
                stack.enter_context(patch.object(processes._SystemSource, "open_job", open_job))
            self.supervisor.tick()
        for evidence, (key, _) in cases.items():
            row = self.ledger.get(key)
            with self.subTest(evidence=evidence):
                if evidence == "unknown":
                    self.assertEqual((row["stopped"], row["probe_unknown"]), (0, 1))
                else:
                    self.assertEqual((row["stopped"], row["stop_reason"]), (1, "spawn-unpublished"))

    def test_slow_input_preparation_never_blocks_stop_observation_of_another_attempt(self):
        from hey_my_buddy.buddy.node.archive import Archives

        preparing, release = Event(), Event()
        self.addCleanup(release.set)
        self.supervisor.archives = Archives(self.root, self.ledger)
        self.supervisor.fetch_input = lambda *_, **__: None

        def prepare(*_):
            preparing.set()
            if not release.wait(timeout=10):
                raise AssertionError("Supervisor blocked while preparing the first attempt")
            raise ValueError("invalid fixture material")

        self.supervisor._prepare_input = prepare
        first = Attempt(self.key.board_id, self.key.node_id, str(uuid.uuid4()), str(uuid.uuid4()), 1)
        second = Attempt(self.key.board_id, self.key.node_id, str(uuid.uuid4()), str(uuid.uuid4()), 1)
        for key in (first, second):
            self.ledger.dispatch(key, key.fact() | {
                "requestSha256": "d" * 64, "executionInput": {"sha256": "e" * 64, "sizeBytes": 1}},
                draining=self.draining)
        self.ledger.cancel(second, {})
        self.supervisor.tick()
        try:
            self.assertTrue(preparing.wait(timeout=3))
            self.assertEqual(self.ledger.get(second)["stop_reason"], "spawn-not-started")
            self.assertFalse(self.supervisor._file_jobs[(first, "input")].done())
        finally:
            release.set()
        self.supervisor._file_jobs[(first, "input")].result(timeout=3)
        self.assertEqual(self.ledger.get(first)["stop_reason"], "launch-material-invalid")

    def test_cleanup_execution_endpoint_accepts_job_empty_stop_evidence(self):
        from hey_my_buddy.protocol.execution import cleanup_execution_endpoint

        result = cleanup_execution_endpoint(self.files, WINDOWS_ROOT, state_dir=self.directory,
                                            stopped_evidence="job-empty")
        self.assertEqual(result, {"status": "already-absent", "reason": None})
