"""ADR-038 survival and isolation across real node and execution processes."""
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from unittest.mock import patch
import uuid

import c_two as cc
from c_two import error as rpc_error

from hey_my_buddy.buddy.node.daemon import _result_file
from hey_my_buddy.buddy.node.ledger import Attempt
from hey_my_buddy.errors import BoardError
from hey_my_buddy.json_codec import decode_strict_json
from hey_my_buddy.paths import native_path
from hey_my_buddy.private_dirs import ensure_private_dir
from hey_my_buddy.private_files import read_bytes
from hey_my_buddy.protocol.execution import fsync_json
from hey_my_buddy.protocol.local_node import configure_local_node
from hey_my_buddy.protocol.node_client import NodeClient, NodeEndpoint, NodeTarget
from hey_my_buddy.protocol.node_control import (
    BOARD_ID_METADATA, NodeControl, NodeExecutionSink, decode_chunk, encode_envelope, node_transport_failed,
)


BOARD_A = "10000000-0000-4000-8000-000000000001"
BOARD_B = "10000000-0000-4000-8000-000000000002"
NODE_ID = "20000000-0000-4000-8000-000000000001"
TOKENS = {BOARD_A: "a" * 64, BOARD_B: "b" * 64}
FIXTURE = Path(__file__).with_name("fixture_execution.py")


class LocalNodeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(
            prefix="node-", dir=os.environ["HMB_CHECKS_TMPDIR"])))
        self.process = None
        self.node_pid = None
        self.epoch = None
        self.attempts = []
        self.clients = []
        self.start_node(capacity=2)
        self.client = self.make_client()

    def start_node(self, capacity=None, *, fixture=False):
        if capacity is not None:
            fsync_json(self.root / "node-config.json", {"nodeId": NODE_ID, "nodeAlias": "local test node",
                       "capacity": capacity, "boards": TOKENS})
        module = "buddy.node.fixture_daemon" if fixture else "hey_my_buddy.buddy.node.daemon"
        args = [str(self.root)] if fixture else ["--state-dir", str(self.root)]
        with (self.root / "daemon.log").open("ab") as log:
            self.process = subprocess.Popen([sys.executable, "-m", module, *args],
                                            stdout=log, stderr=log, stdin=subprocess.DEVNULL,
                                            env=os.environ | {
                                                "C2_RELAY_ANCHOR_ADDRESS": "http://127.0.0.1:1",
                                                "C2_ENV_FILE": str(self.root / "missing-c2.env"),
                                                "C2_IPC_ROOT": str(self.root / "ignored-ipc-root"),
                                            })
        def started():
            if self.process.poll() is not None:
                self.fail((self.root / "daemon.log").read_text())
            endpoint = self.root / "node.json"
            try:
                raw = read_bytes(endpoint)
            except FileNotFoundError:
                return None
            info = decode_strict_json(raw)
            return info if info["runtimeIdentity"] != self.epoch else None

        info = self.until(started)
        self.epoch = info["runtimeIdentity"]
        self.node_pid = info["pid"]

    def make_client(self, board=BOARD_A, **options):
        client = NodeClient(board, {NODE_ID: NodeTarget(
            TOKENS[board], lambda: NodeEndpoint.read_local(self.root / "node.json"))}, **options)
        self.clients.append(client)
        return client

    def stop_node(self, kill=False):
        if self.process is None:
            return
        real = None
        if os.name == "nt" and self.node_pid is not None:
            import psutil
            try:
                real = psutil.Process(self.node_pid)
            except psutil.NoSuchProcess:
                real = None
        if self.process.poll() is None:
            if os.name == "nt":
                if not kill:
                    client = NodeClient(BOARD_A, {NODE_ID: NodeTarget(
                        TOKENS[BOARD_A], lambda: NodeEndpoint.read_local(self.root / "node.json"))}, timeout=3)
                    try:
                        client.call("node_stop", {"boardId": BOARD_A, "nodeId": NODE_ID, "requireIdle": False})
                    except (BoardError, rpc_error.CCBaseError, FileNotFoundError, OSError):
                        kill = True
                    finally:
                        client.close()
                if kill:
                    if real is not None:
                        try:
                            real.kill()
                        except Exception:
                            pass
                    self.process.kill()
            else:
                self.process.kill() if kill else self.process.terminate()
        self.process.wait(timeout=15)
        if real is not None:
            try:
                real.wait(timeout=15)
            except Exception:
                pass
        if not kill and os.name != "nt":
            self.assertEqual(self.process.returncode, 0, (self.root / "daemon.log").read_text())
        self.process = None
        self.node_pid = None

    def tearDown(self):
        try:
            for name in ("release-stream", "release-info", "release-admission", "release-intent", "release-marker"):
                (self.root / name).touch()
            for name in ("block-stream", "block-info", "block-admission", "block-intent", "block-marker"):
                (self.root / name).unlink(missing_ok=True)
            if self.attempts:
                if not self.process or self.process.poll() is not None:
                    self.start_node()
                clients = {board: self.make_client(board) for board in TOKENS}
                for key in self.attempts:
                    client = clients[key["boardId"]]
                    view = client.query_attempt(key)
                    if not view["stopped"] and view["status"] != "unknown":
                        client.call("cancel_attempt", {**key, "force": True})
                        self.until(lambda: client.query_attempt(key)["stopped"])
        finally:
            for client in self.clients:
                client.close()
            self.stop_node()

    def until(self, operation, timeout=12):
        until = time.monotonic() + timeout
        while True:
            result = operation()
            if result:
                return result
            if time.monotonic() >= until:
                logs = (self.root / "daemon.log").read_text()
                for path in self.root.glob("attempts/**/execution.stderr.log"):
                    logs += f"\n{path.name}\n{path.read_text()}"
                self.fail(f"Timed out waiting for node evidence\n{logs}")
            time.sleep(0.04)

    def key(self, board=BOARD_A):
        fact = {"boardId": board, "nodeId": NODE_ID, "taskId": str(uuid.uuid4()),
                "attemptId": str(uuid.uuid4()), "generation": 1}
        self.attempts.append(fact)
        return fact

    def directory(self, key):
        return Attempt.from_fact(key).directory(self.root) / "files"

    def dispatch(self, key, mode="wait", *, client=None, suffix=None, **fields):
        spec = {"command": [sys.executable, str(FIXTURE), mode], **fields}
        digest = hashlib.sha256(repr(spec).encode()).hexdigest()
        return (client or self.client).dispatch_attempt({**key, **spec, "requestSha256": digest}, suffix=suffix)

    def started(self, key):
        self.until(lambda: (self.directory(key) / "started").exists())
        view = self.client.query_attempt(key)
        self.assertTrue(view["identityConfirmed"])
        return (self.directory(key) / "spawns").read_text().splitlines()

    def await_state(self, key, status, *, stopped=None, client=None):
        def match():
            view = (client or self.client).query_attempt(key)
            if view["status"] == status and (stopped is None or view["stopped"] == stopped):
                return view
            return None

        return self.until(match)

    def archive_fact(self, key, view):
        return {**key, "archiveSha256": view["archiveSha256"]}

    @contextmanager
    def raw(self, *, sink=False):
        value = decode_strict_json((self.root / ("sink.json" if sink else "node.json")).read_bytes())
        runtime = cc.Runtime()
        runtime.set_local_endpoint(root=value["ipcRoot"])
        raw = runtime.connect(NodeExecutionSink if sink else NodeControl,
                              name=value["name"], address=value["address"], timeout=5)
        try:
            yield raw
        finally:
            cc.close(raw)
            self.assertTrue(runtime.shutdown(timeout=5)["completed"])

    def test_01_restart_after_admission_before_any_spawn(self):
        self.stop_node()
        (self.root / "block-admission").touch()
        self.start_node(fixture=True)
        key = self.key()
        self.assertEqual(self.dispatch(key)["status"], "accepted")
        self.until(lambda: (self.root / "admitted").exists())
        self.assertTrue((native_path(self.directory(key).parent) / "execution.stdout.log").exists())
        self.assertFalse((self.directory(key).parent / "spawn.intent").exists())
        self.stop_node(kill=True)
        self.start_node()
        self.client = self.make_client()
        spawn = self.started(key)
        self.assertEqual(self.dispatch(key)["status"], "running")
        self.assertEqual(self.started(key), spawn)
        self.assertEqual(len(spawn), 1)

    @unittest.skipIf(os.name == "nt", "Inherited POSIX spawn gate")
    def test_01b_restart_after_intent_before_popen_proves_no_execution(self):
        self.stop_node()
        (self.root / "block-intent").touch()
        self.start_node(fixture=True)
        key = self.key()
        self.dispatch(key)
        self.until(lambda: (self.root / "intent-written").exists())
        self.stop_node(kill=True)
        self.start_node()
        self.client = self.make_client()
        stopped = self.await_state(key, "interrupted", stopped=True)
        self.assertEqual(stopped["stopReason"], "spawn-unpublished")
        self.assertEqual(self.dispatch(key)["status"], "interrupted")
        self.assertFalse((self.directory(key) / "spawns").exists())

    @unittest.skipIf(os.name == "nt", "Inherited POSIX spawn gate")
    def test_01c_restart_adopts_a_fork_still_before_its_spawn_marker(self):
        self.stop_node()
        (self.root / "block-marker").touch()
        self.start_node(fixture=True)
        key = self.key()
        self.dispatch(key)
        self.until(lambda: (self.root / "popen-returned").exists())
        self.assertFalse((self.directory(key).parent / "spawn.marker").exists())
        self.stop_node(kill=True)
        self.start_node()
        self.client = self.make_client()
        self.assertEqual(self.dispatch(key)["status"], "accepted")
        (self.root / "release-marker").touch()
        self.assertEqual(len(self.started(key)), 1)

    def test_02_busy_is_keyed_refusal_with_no_late_spawn(self):
        self.stop_node()
        self.start_node(capacity=1)
        first, second = self.key(), self.key()
        self.dispatch(first, "cancel")
        self.started(first)
        refused = self.dispatch(second, suffix="capacity")
        self.assertEqual((refused["status"], refused["errorCode"]), ("busy", "NODE_CAPACITY_BUSY"))
        self.assertEqual(self.client.query_attempt(second)["status"], "unknown")
        self.client.call("cancel_attempt", first)
        self.await_state(first, "cancelled", stopped=True)
        self.assertEqual(self.dispatch(second, suffix="capacity"), refused)
        self.assertFalse(self.directory(second).exists())
        self.assertEqual(self.dispatch(second, suffix="fresh")["status"], "accepted")
        self.assertEqual(len(self.started(second)), 1)

    def test_03_cancel_tombstone_survives_restart(self):
        key = self.key()
        cancelled = self.client.call("cancel_attempt", key)
        self.assertTrue(cancelled["tombstoned"])
        self.stop_node()
        self.start_node()
        self.client = self.make_client()
        refused = self.dispatch(key)
        self.assertEqual(refused["status"], "tombstoned")
        self.assertTrue(refused["stopped"])
        self.assertFalse(self.directory(key).exists())

    def test_04_duplicate_and_conflicting_dispatch(self):
        key = self.key()
        admitted = self.dispatch(key, suffix="duplicate")
        self.assertEqual(self.dispatch(key, suffix="duplicate"), admitted)
        self.started(key)
        self.assertEqual(self.dispatch(key, suffix="replay")["status"], "running")
        conflict = self.dispatch(key, "crash", suffix="conflict")
        self.assertEqual(conflict["errorCode"], "NODE_REQUEST_CONFLICT")
        self.assertEqual(len(self.started(key)), 1)

    def test_05_auth_and_independent_execution_endpoint(self):
        key = self.key()
        fact = {**key, "requestSha256": "1" * 64, "command": [sys.executable, str(FIXTURE), "wait"]}
        with self.raw() as raw, encode_envelope(fact) as request:
            for board, token, prefix in ((BOARD_A, "", BOARD_A), (BOARD_B, TOKENS[BOARD_A], BOARD_B),
                                         (BOARD_A, TOKENS[BOARD_A], BOARD_B)):
                with cc.with_call_options(raw, timeout=3, metadata={BOARD_ID_METADATA: board, "token": token}) as proxy:
                    with self.assertRaises(rpc_error.AdmissionDenied) as denied:
                        cc.with_call_id(proxy.dispatch_attempt, f"{prefix}_auth")(request)
                self.assertEqual(int(denied.exception.code), 724)
                self.assertEqual(denied.exception.transport_phase, "pre_dispatch")
            with cc.with_call_options(raw, timeout=3, metadata={BOARD_ID_METADATA: BOARD_B, "token": TOKENS[BOARD_B]}) as proxy:
                with self.assertRaises(rpc_error.ResourceExecutionError):
                    cc.with_call_id(proxy.dispatch_attempt, f"{BOARD_B}_body")(request)
        self.assertEqual(self.client.query_attempt(key)["status"], "unknown")
        with self.raw(sink=True) as raw, encode_envelope(key) as request:
            with cc.with_call_options(raw, timeout=3, metadata={"token": TOKENS[BOARD_A]}) as proxy:
                with self.assertRaises(rpc_error.AdmissionDenied):
                    proxy.cancel_state(request)

    def test_06_offline_client_identity_and_archive_ack(self):
        key = self.key()
        self.dispatch(key)
        self.assertTrue(self.client.close())
        directory = self.directory(key)
        self.until(lambda: (directory / "started").exists())
        (directory / "finish").touch()
        self.until(lambda: (directory / "acknowledged").exists())
        self.client = self.make_client()
        view = self.await_state(key, "archived", stopped=True)
        fact = self.archive_fact(key, view)
        destination = self.client.pull_archive(fact, self.root / "pulled.tar")
        self.assertEqual(hashlib.sha256(destination.read_bytes()).hexdigest(), fact["archiveSha256"])
        with tarfile.open(destination) as bundle:
            self.assertEqual(bundle.getnames(), ["manifest.json", "receipt"])
            manifest = decode_strict_json(bundle.extractfile("manifest.json").read())
            receipt = bundle.extractfile("receipt").read()
        self.assertEqual(manifest["attempt"], key)
        self.assertEqual(manifest["requestSha256"], view["requestSha256"])
        self.assertEqual(hashlib.sha256(receipt).hexdigest(), view["receiptSha256"])
        self.assertEqual(view["archiveBytes"], destination.stat().st_size)
        stable = destination.read_bytes()
        with (directory.parent / "archive" / "result.tar").open("r+b") as damaged:
            damaged.write(b"x")
        with self.assertRaisesRegex(BoardError, "expected archive digest"):
            self.client.pull_archive(fact, destination)
        self.assertEqual(destination.read_bytes(), stable)
        self.assertEqual(list(self.root.glob(".node-archive-*")), [])

    def test_07_restart_adopts_identity_and_child_can_submit(self):
        key = self.key()
        self.dispatch(key)
        before = self.started(key)
        self.stop_node(kill=True)
        self.start_node()
        self.client = self.make_client()
        self.assertEqual(self.started(key), before)
        (self.directory(key) / "finish").touch()
        view = self.await_state(key, "archived", stopped=True)
        self.assertTrue(view["archiveSha256"])
        self.assertEqual(self.started(key), before)

    def test_07b_authenticated_stop_detaches_the_running_child(self):
        key = self.key()
        self.dispatch(key)
        before = self.started(key)
        self.assertTrue(self.client.call("node_stop", {"boardId": BOARD_A, "nodeId": NODE_ID})["accepted"])
        self.assertEqual(self.process.wait(timeout=10), 0)
        self.start_node()
        self.client = self.make_client()
        self.assertEqual(self.started(key), before)
        (self.directory(key) / "finish").touch()
        self.await_state(key, "archived", stopped=True)

    def test_08_stop_observation_rechecks_archive_completed_in_its_window(self):
        self.stop_node()
        self.start_node(fixture=True)
        key = self.key()
        self.dispatch(key)
        self.started(key)
        directory = self.directory(key)
        (directory / "observe-race").touch()
        self.until(lambda: (directory / "observing").exists())
        self.assertFalse(self.client.query_attempt(key)["stopped"])
        self.assertFalse((directory.parent / "archive" / "archive.ready").exists())
        (directory / "finish").touch()
        view = self.await_state(key, "archived", stopped=True)
        self.assertTrue(view["archiveSha256"])

    def test_09_uncancelled_death_is_interrupted(self):
        key = self.key()
        self.dispatch(key, "crash")
        state = self.await_state(key, "interrupted", stopped=True)
        self.assertFalse(state["cancelRequested"])
        self.assertEqual(state["exitCode"], 17)

    def test_cancel_grace_expires_on_node_even_if_child_ignores_it(self):
        key = self.key()
        self.dispatch(key, "wait")
        self.started(key)
        before = time.monotonic()
        self.client.call("cancel_attempt", {**key, "graceSeconds": 0.8})
        self.await_state(key, "cancelled", stopped=True)
        self.assertGreaterEqual(time.monotonic() - before, 0.8)

    def test_10_cleanup_binds_stop_and_digest_and_keeps_tombstone(self):
        key = self.key()
        self.dispatch(key, "hold")
        self.started(key)
        directory = self.directory(key)
        (directory / "finish").touch()
        state = self.await_state(key, "archived", stopped=False)
        archive = self.archive_fact(key, state)
        with self.assertRaisesRegex(rpc_error.ResourceExecutionError, "confirmed execution stop") as refused:
            self.client.call("cleanup_archive", archive)
        self.assertEqual(refused.exception.details.get("error_code"), "archived_alive")
        with self.assertRaisesRegex(rpc_error.ResourceExecutionError, "digest does not match"):
            self.client.call("cleanup_archive", {**archive, "archiveSha256": "0" * 64})
        (directory / "exit").touch()
        self.await_state(key, "archived", stopped=True)
        self.assertFalse(self.client.call("cleanup_archive", archive)["alreadyCleaned"])
        self.assertFalse((directory.parent / "archive" / "result.tar").exists())
        self.stop_node()
        self.start_node()
        self.client = self.make_client()
        self.assertTrue(self.client.call("cleanup_archive", archive)["alreadyCleaned"])
        self.assertEqual(self.dispatch(key, "hold")["status"], "cleaned")

    def test_cross_board_and_old_generation_bindings(self):
        first = self.key()
        later = {**first, "generation": 2}
        foreign = {**first, "boardId": BOARD_B}
        self.attempts.extend((later, foreign))
        self.dispatch(first, "hold")
        self.started(first)
        self.dispatch(later)
        self.started(later)
        (self.directory(first) / "finish").touch()
        archive = self.archive_fact(first, self.await_state(first, "archived", stopped=False))
        other = self.make_client(BOARD_B)
        self.assertEqual(other.query_attempt(foreign)["status"], "unknown")
        self.assertFalse(other.call("send_inquiry", foreign)["accepted"])
        self.assertTrue(other.call("cancel_attempt", foreign)["tombstoned"])
        for wrong in ({**archive, "boardId": BOARD_B}, {**archive, "generation": 2}):
            client = other if wrong["boardId"] == BOARD_B else self.client
            with self.assertRaisesRegex(rpc_error.ResourceExecutionError, "No archive"):
                client.call("cleanup_archive", wrong)
            with self.assertRaisesRegex(rpc_error.ResourceExecutionError, "No archive"):
                client.pull_archive(wrong, self.root / "wrong.tar")
        self.assertFalse((self.root / "wrong.tar").exists())
        self.assertFalse(self.client.query_attempt(first)["cancelRequested"])
        self.assertEqual(self.client.query_attempt(later)["status"], "running")
        info = other.call("node_info", {"boardId": BOARD_B, "nodeId": NODE_ID})
        self.assertEqual(info["activeCount"], 0)

    def test_slow_stream_does_not_hold_cancel_or_query_and_close_keeps_slot(self):
        self.stop_node()
        self.start_node(fixture=True)
        first, second = self.key(), self.key()
        self.dispatch(first, "large")
        self.started(first)
        (self.directory(first) / "finish").touch()
        archive = self.archive_fact(first, self.await_state(first, "archived", stopped=True))
        self.dispatch(second, "wait")
        self.started(second)
        (self.root / "block-stream").touch()
        client = self.make_client(timeout=2, close_timeout=0.02, max_pending=3)
        with client.archive_stream(archive) as stream:
            with next(stream) as chunk:
                self.assertEqual(decode_chunk(chunk)[0], 0)
            self.until(lambda: (self.root / "stream-blocked").exists())
            self.assertTrue(client.call("cancel_attempt", {**second, "force": True})["accepted"])
            self.await_state(second, "cancelled", stopped=True, client=client)
            self.assertEqual(client.call("node_info", {"boardId": BOARD_A, "nodeId": NODE_ID})["activeCount"], 0)
        self.assertEqual(client.pending_calls(NODE_ID), 2)
        (self.root / "release-stream").touch()
        self.until(lambda: client.call("node_info", {"boardId": BOARD_A, "nodeId": NODE_ID})
                   and client.pending_calls(NODE_ID) == 1)

    def test_proxy_reconnect_queries_attempt_and_re_subscribes_to_hints(self):
        key = self.key()
        self.dispatch(key)
        before = self.started(key)
        old_raw = self.client.targets[NODE_ID].raw
        self.stop_node(kill=True)
        self.start_node()
        with self.assertRaises(rpc_error.CCBaseError) as failed:
            self.client.query_attempt(key)
        self.assertTrue(node_transport_failed(failed.exception))
        with self.assertRaises(rpc_error.ResourceClosed):
            cc.observe.connection_observation(old_raw)
        self.until(self._retry_info)
        self.assertEqual(self.client.observations(NODE_ID)[0]["status"], "running")
        (self.directory(key) / "finish").touch()
        self.assertGreater(self.client.next_change(NODE_ID), 0)
        self.await_state(key, "archived", stopped=True)
        self.assertEqual(self.started(key), before)

    def _retry_info(self):
        try:
            return self.client.call("node_info", {"boardId": BOARD_A, "nodeId": NODE_ID})
        except BoardError as error:
            if error.code != "NODE_RECONNECT_BACKOFF":
                raise
            return None

    def test_isolated_call_timeout_leaves_proxy_and_concurrent_reads_usable(self):
        self.stop_node()
        self.start_node(fixture=True)
        key = self.key()
        self.dispatch(key)
        self.started(key)
        info = {"boardId": BOARD_A, "nodeId": NODE_ID}
        (self.root / "block-info").touch()
        with self.assertRaises(rpc_error.CallDeadlineExceeded):
            self.client.call("node_info", info, timeout=0.1)
        self.assertTrue((self.root / "info-blocked").exists())
        self.assertEqual(self.client.query_attempt(key)["status"], "running")
        self.assertEqual(self.client.pending_calls(NODE_ID), 1)
        (self.root / "release-info").touch()


class DiscoveryResultTests(unittest.TestCase):
    def test_discover_removes_its_result_file(self):
        state = Path(self.enterContext(tempfile.TemporaryDirectory(dir=os.environ["HMB_CHECKS_TMPDIR"])))
        node = configure_local_node(state, BOARD_A, NODE_ID, "local test node", capacity=1)
        self.addCleanup(node.client.close)
        directory = ensure_private_dir(node.root / "boards" / BOARD_A)
        details = {"codex": {"discovery": {"harness": "codex", "available": False}}}
        first = _result_file(directory, "harnesses", details)
        second = _result_file(directory, "harnesses", details)

        with patch.object(node, "call", side_effect=[{"resultFile": first}, {"resultFile": second}]):
            self.assertEqual(node.discover("codex"), details["codex"])
            self.assertEqual(list(directory.glob("harnesses-*.json")), [Path(second["path"])])
            self.assertEqual(node.discover("codex"), details["codex"])
            self.assertEqual(list(directory.glob("harnesses-*.json")), [])


if __name__ == "__main__":
    unittest.main()
