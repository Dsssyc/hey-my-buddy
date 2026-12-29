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
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

import c_two as cc
from c_two import error as rpc_error

from hey_my_buddy.buddy.node.daemon import NodeRuntime
from hey_my_buddy.buddy.node.ledger import Attempt
from hey_my_buddy.errors import BoardError
from hey_my_buddy.json_codec import decode_strict_json
from hey_my_buddy.paths import native_path
from hey_my_buddy.private_dirs import ensure_private_dir
from hey_my_buddy.private_files import read_bytes
from hey_my_buddy.protocol.execution import fsync_json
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

    def start_node(self, capacity=None, *, fixture=False, remote=False):
        if capacity is not None:
            fixture_bridge = "30000000-0000-4000-8000-000000000001"
            boards = {board: {"token": token, "peerNodeId": board, "peerNodeName": "fixture",
                              "pairedAt": "now", "state": "active", "bridgeId": fixture_bridge}
                      for board, token in TOKENS.items()}
            fsync_json(self.root / "node-config.json", {"nodeId": NODE_ID, "nodeName": "local test node",
                       "capacity": capacity, "boards": boards})
        module = "buddy.node.fixture_daemon"
        args = [str(self.root), "--remote" if remote else str(self.root)]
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
        self.ledger_id = decode_strict_json(read_bytes(self.root / "node-config.json"))["ledgerId"]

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
            if kill:
                if real is not None and real.pid != self.process.pid:
                    real.kill()
                else:
                    self.process.kill()
            else:
                (self.root / "close-fixture").touch()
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
            for name in ("release-stream", "release-info", "release-admission", "release-intent", "release-marker", "release-seal"):
                (self.root / name).touch()
            for name in ("block-stream", "block-info", "block-admission", "block-intent", "block-marker", "block-seal"):
                (self.root / name).unlink(missing_ok=True)
            if self.attempts:
                if not self.process or self.process.poll() is not None:
                    self.start_node()
                clients = {board: self.make_client(board) for board in TOKENS}
                for key in self.attempts:
                    client = clients[key["boardId"]]
                    view = client.query_attempt(key)
                    if not view["stopped"] and view["status"] != "unknown":
                        client.call("cancel_attempt", {**key, "ledgerId": self.ledger_id, "force": True})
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
        return (client or self.client).dispatch_attempt({**key, **spec, "requestSha256": digest, "ledgerId": self.ledger_id}, suffix=suffix)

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
        (self.root / "block-admission").unlink()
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
        stopped = self.await_state(key, "archived", stopped=True)
        self.assertEqual(stopped["stopReason"], "spawn-unpublished")
        self.assertIn(self.dispatch(key)["status"], ("sealing", "archived"))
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
        self.client.call("cancel_attempt", first | {"ledgerId": self.ledger_id})
        self.await_state(first, "archived", stopped=True)
        self.assertEqual(self.dispatch(second, suffix="capacity"), refused)
        self.assertFalse(self.directory(second).exists())
        self.assertEqual(self.dispatch(second, suffix="fresh")["status"], "accepted")
        self.assertEqual(len(self.started(second)), 1)

    def test_03_cancel_tombstone_survives_restart(self):
        key = self.key()
        cancelled = self.client.call("cancel_attempt", key | {"ledgerId": self.ledger_id})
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
        with self.assertRaisesRegex(BoardError, "bound digest"):
            self.client.pull_archive(fact, destination)
        self.assertEqual(destination.read_bytes(), stable)
        self.assertEqual(list(self.root.glob(".node-stream-*")), [])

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

    def test_07b_runtime_close_detaches_the_running_child(self):
        key = self.key()
        self.dispatch(key)
        before = self.started(key)
        self.stop_node()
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
        state = self.await_state(key, "archived", stopped=True)
        self.assertEqual(state["archiveKind"], "interrupted")
        self.assertFalse(state["cancelRequested"])
        self.assertEqual(state["exitCode"], 17)
        report = self.receipt(key, state)["report"]
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["terminationReason"], "interrupted")
        self.assertEqual(report["result"]["interruptionEvidence"], {"kind": state["stopReason"]})

    def receipt(self, key, state):
        path = self.client.pull_archive(self.archive_fact(key, state), self.root / "evidence.tar")
        with tarfile.open(path) as archive, archive.extractfile("receipt") as stream:
            return decode_strict_json(stream.read())

    def test_fixed_normal_receipt_wins_even_without_a_sink_callback(self):
        key = self.key()
        self.dispatch(key, "receipt-only")
        state = self.await_state(key, "archived", stopped=True)
        self.assertEqual(state["archiveKind"], "normal")
        self.assertEqual(self.receipt(key, state)["report"]["status"], "ok")
        self.assertEqual(state["exitCode"], 18)

    def test_restart_recovers_a_proven_stop_during_sealing(self):
        self.stop_node()
        self.start_node(fixture=True)
        self.client = self.make_client()
        (self.root / "block-seal").touch()
        key = self.key()
        self.dispatch(key, "crash")
        self.until((self.root / "sealing").exists)
        pending = self.await_state(key, "sealing", stopped=True)
        self.assertNotIn("archiveSha256", pending)
        self.stop_node(kill=True)
        (self.root / "block-seal").unlink()
        self.start_node()
        self.client = self.make_client()
        state = self.await_state(key, "archived", stopped=True)
        self.assertEqual(state["archiveKind"], "interrupted")
        self.assertEqual(state["ledgerId"], pending["ledgerId"])
        self.assertEqual(state["stopReason"], pending["stopReason"])
        self.assertEqual(self.receipt(key, state)["report"]["status"], "failed")

    def test_sealing_blocks_only_the_bound_workspace(self):
        from hey_my_buddy.buddy.node.ledger import Ledger
        from hey_my_buddy.buddy.node.managed_workspaces import ManagedWorkspaces

        self.stop_node()
        ledger = Ledger(self.root / "node.sqlite3", NODE_ID, 2, ledger_id=self.ledger_id)
        managed = ManagedWorkspaces(self.root, ledger, dict)
        state = self.root / "boards" / BOARD_B
        allocation_id, unrelated = "ws-" + "1" * 32, "ws-" + "2" * 32
        checkout = managed.allocation(state, BOARD_B, allocation_id, "scratch", "Process", "Sealing")
        other = managed.allocation(state, BOARD_B, unrelated, "scratch", "Unrelated", "")
        ledger.close()
        self.start_node(fixture=True)
        self.client = self.make_client(BOARD_B)
        (self.root / "block-seal").touch()
        key = self.key(BOARD_B)
        self.dispatch(key, "crash", allocationId=allocation_id)
        self.until((self.root / "sealing").exists)
        self.await_state(key, "sealing", stopped=True)

        cleanup = {"boardId": BOARD_B, "nodeId": NODE_ID, "allocationId": allocation_id, "ledgerId": self.ledger_id}
        self.assertEqual(self.client.call("cleanup_workspace", cleanup), {"accepted": False, "cleaned": False})
        self.assertEqual(self.client.call("cleanup_workspace", cleanup | {"allocationId": unrelated}),
                         {"accepted": True, "cleaned": True})
        self.assertFalse(other.exists())
        self.assertTrue(checkout.is_dir())

        (self.root / "release-seal").touch()
        self.await_state(key, "archived", stopped=True)
        self.assertEqual(self.client.call("cleanup_workspace", cleanup), {"accepted": True, "cleaned": True})
        self.assertFalse(checkout.exists())
        self.stop_node()
        self.attempts.remove(key)

    def test_remote_control_has_no_whole_node_stop(self):
        key = self.key(BOARD_B)
        other = self.make_client(BOARD_B)
        self.dispatch(key, client=other)
        self.assertFalse(hasattr(NodeControl, "node_stop"))
        self.assertFalse(other.query_attempt(key)["stopped"])

    def test_remote_mode_requires_structured_input_and_refuses_search_path(self):
        self.stop_node()
        self.start_node(remote=True)
        self.client = self.make_client()
        key = self.key()
        with self.assertRaisesRegex(rpc_error.ResourceExecutionError, "structured executionInput"):
            self.dispatch(key)
        self.assertEqual(self.client.query_attempt(key)["status"], "unknown")
        with self.assertRaises(BoardError) as refused:
            self.client.refresh_harnesses({"boardId": BOARD_A, "nodeId": NODE_ID, "searchPath": "custom"})
        self.assertEqual(refused.exception.code, "NODE_CATALOG_STREAM")
        with self.assertRaises(ValueError):
            self.client.call("get_catalog_snapshot", {"boardId": BOARD_A, "nodeId": NODE_ID})
        snapshot = self.client.get_catalog_snapshot({"boardId": BOARD_A, "nodeId": NODE_ID})
        self.assertIn("catalogDigest", snapshot)
        self.stop_node()
        self.attempts.remove(key)

    def test_cancel_grace_expires_on_node_even_if_child_ignores_it(self):
        key = self.key()
        self.dispatch(key, "wait")
        self.started(key)
        before = time.monotonic()
        self.client.call("cancel_attempt", {**key, "graceSeconds": 0.8, "ledgerId": self.ledger_id})
        self.await_state(key, "archived", stopped=True)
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
        self.assertTrue(other.call("cancel_attempt", foreign | {"ledgerId": self.ledger_id})["tombstoned"])
        for wrong in ({**archive, "boardId": BOARD_B}, {**archive, "generation": 2}):
            client = other if wrong["boardId"] == BOARD_B else self.client
            with self.assertRaisesRegex(rpc_error.ResourceExecutionError, "No archive"):
                client.call("cleanup_archive", wrong)
            with self.assertRaisesRegex(rpc_error.ResourceExecutionError, "No archive"):
                client.pull_archive(wrong, self.root / "wrong.tar")
        self.assertFalse((self.root / "wrong.tar").exists())
        self.assertFalse(self.client.query_attempt(first)["cancelRequested"])
        self.await_state(later, "running", stopped=False)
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
            self.assertTrue(client.call("cancel_attempt", {**second, "force": True, "ledgerId": self.ledger_id})["accepted"])
            self.await_state(second, "archived", stopped=True, client=client)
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


class LedgerIdentityTests(unittest.TestCase):
    def test_initialized_node_refuses_missing_or_replaced_ledger(self):
        with tempfile.TemporaryDirectory(dir=os.environ["HMB_CHECKS_TMPDIR"]) as temp:
            root = Path(temp)
            config = root / "node-config.json"
            fsync_json(config, {"nodeId": NODE_ID, "nodeName": "node", "capacity": 1, "boards": TOKENS})
            node = NodeRuntime(root)
            node._load()
            node.ledger.close()
            path = root / "node.sqlite3"
            original = decode_strict_json(read_bytes(config))
            path.unlink()
            with self.assertRaises(BoardError) as missing:
                node._load()
            self.assertEqual(missing.exception.code, "NODE_LEDGER_MISSING")
            self.assertFalse(path.exists())
            from hey_my_buddy.buddy.node.ledger import Ledger

            replacement = Ledger(path, NODE_ID, 1)
            replacement.close()
            with self.assertRaises(BoardError) as mismatch:
                node._load()
            self.assertEqual(mismatch.exception.code, "NODE_LEDGER_MISMATCH")
            self.assertEqual(decode_strict_json(read_bytes(config)), original)


class InboundOwnershipTests(unittest.TestCase):
    def node(self, boards):
        root = Path(self.enterContext(tempfile.TemporaryDirectory(
            prefix="inbound-node-", dir=os.environ["HMB_CHECKS_TMPDIR"])))
        fsync_json(root / "node-config.json", {"nodeId": NODE_ID, "nodeName": "node", "capacity": 2,
                                               "boards": boards})
        node = NodeRuntime(root)
        node.local_board_id = BOARD_A
        node._load()
        self.addCleanup(node.ledger.close)
        return node

    def test_draining_revocation_blocks_new_dispatch_but_preserves_settlement(self):
        node = self.node({BOARD_A: TOKENS[BOARD_A]})
        peer_node_id = str(uuid.uuid4())
        bridge_id = str(uuid.uuid4())
        record = {"boardId": BOARD_B, "token": TOKENS[BOARD_B], "peerNodeId": peer_node_id,
                  "peerNodeName": "borrowed source", "pairedAt": "2026-12-18T12:00:00Z", "state": "active",
                  "bridgeId": bridge_id}
        self.assertEqual(node.grant_inbound(record), record)
        self.assertEqual(node.grant_inbound(record), record)
        self.assertNotIn("boardInputs", node._configuration())
        key = Attempt(BOARD_B, NODE_ID, str(uuid.uuid4()), str(uuid.uuid4()), 1)
        node.ledger.dispatch(key, key.fact() | {"requestSha256": "a" * 64}, draining=node.draining)
        listed, = node.list_inbound_attempts()
        self.assertEqual((listed["boardId"], listed["sourceNodeName"], listed["ledgerId"]),
                         (BOARD_B, record["peerNodeName"], node.ledger.ledger_id))
        for binding, ledger_id, code in (
            (key.fact() | {"nodeId": str(uuid.uuid4())}, node.ledger.ledger_id, "NODE_STOP_BINDING"),
            (key.fact(), str(uuid.uuid4()), "NODE_STOP_BINDING"),
            (key.fact() | {"generation": 2}, node.ledger.ledger_id, "NODE_ATTEMPT_MISSING"),
        ):
            with self.subTest(binding=binding, ledgerId=ledger_id), self.assertRaises(BoardError) as refused:
                node.stop_inbound_attempt(binding, ledger_id=ledger_id)
            self.assertEqual(refused.exception.code, code)
        stopped = node.stop_inbound_attempt(key.fact(), ledger_id=node.ledger.ledger_id)
        self.assertEqual((stopped["stopInitiator"], stopped["terminationReason"]),
                         ("node-owner", "node-owner-stop"))
        self.assertEqual(node.revoke_inbound(BOARD_B), {"boardId": BOARD_B,
                          "state": "draining-revoked", "peerNodeId": peer_node_id})
        metadata = {BOARD_ID_METADATA: BOARD_B, "token": TOKENS[BOARD_B]}
        for target in ("dispatch_attempt", "refresh_harnesses", "set_local_buddy_enabled"):
            denied = node._board_admission(SimpleNamespace(metadata=metadata, target=target, call_id=None), bridge_id=bridge_id)
            self.assertFalse(denied._allowed)
            self.assertIn("draining", denied._message)
        for target in ("query_attempt", "cancel_attempt", "pull_archive", "cleanup_archive"):
            allowed = node._board_admission(SimpleNamespace(metadata=metadata, target=target, call_id=None), bridge_id=bridge_id)
            self.assertTrue(allowed._allowed)
        unknown = Attempt(BOARD_B, NODE_ID, str(uuid.uuid4()), str(uuid.uuid4()), 1)
        with self.assertRaises(BoardError) as denied:
            node.control.cancel_attempt.operation(node.control, unknown.fact())
        self.assertEqual(denied.exception.code, "NODE_INBOUND_REVOKED")
        self.assertIsNone(node.ledger.get(unknown))
        impersonation = node._board_admission(SimpleNamespace(
            metadata={BOARD_ID_METADATA: BOARD_A, "token": TOKENS[BOARD_A]}, target="query_attempt", call_id=None), bridge_id=bridge_id)
        self.assertFalse(impersonation._allowed)
        self.assertTrue(node.ledger.inbound_pending(BOARD_B))
        node.ledger.record_stop(key, "spawn-not-started", None)
        self.assertTrue(node.ledger.inbound_pending(BOARD_B))
        node._finish_inbound_revocation(BOARD_B)
        self.assertIn(BOARD_B, decode_strict_json(read_bytes(node.root / "node-config.json"))["boards"])
        node.ledger.acknowledge_tombstone(key)
        self.assertFalse(node.ledger.inbound_pending(BOARD_B))
        node._finish_inbound_revocation(BOARD_B)
        final = decode_strict_json(read_bytes(node.root / "node-config.json"))
        self.assertNotIn(BOARD_B, final["boards"])
        self.assertNotIn("boardInputs", final)
        # A call admitted before final revocation must not recreate a tombstone
        # after the credential has been removed.
        with self.assertRaises(BoardError) as revoked:
            node.control.cancel_attempt.operation(node.control, unknown.fact())
        self.assertEqual(revoked.exception.code, "NODE_INBOUND_REVOKED")
        self.assertIsNone(node.ledger.get(unknown))

    def test_legacy_string_grant_can_drain_across_restart(self):
        node = self.node({BOARD_A: TOKENS[BOARD_A]})
        config = node._configuration()
        config['boards'][BOARD_B] = TOKENS[BOARD_B]
        fsync_json(node.root / 'node-config.json', config)
        key = Attempt(BOARD_B, NODE_ID, str(uuid.uuid4()), str(uuid.uuid4()), 1)
        node.ledger.dispatch(key, key.fact() | {"requestSha256": "b" * 64}, draining=node.draining)
        node.wake.clear()
        self.assertEqual(node.revoke_inbound(BOARD_B), {"boardId": BOARD_B,
                          "state": "draining-revoked", "peerNodeId": None})
        row = node.ledger.get(key)
        self.assertEqual((row["cancel_requested"], row["force"], row["stop_initiator"], row["stop_purpose"]),
                         (1, 1, "node-owner", "end"))
        self.assertTrue(node.wake.is_set())
        node.ledger.close()
        reopened = NodeRuntime(node.root)
        reopened.local_board_id = BOARD_A
        reopened._load()
        self.addCleanup(reopened.ledger.close)
        self.assertTrue(reopened.ledger.inbound_pending(BOARD_B))
        self.assertEqual(reopened._configuration()["boards"][BOARD_B], TOKENS[BOARD_B])

    def test_old_active_attempt_remains_visible_after_many_newer_results(self):
        node = self.node(TOKENS)
        older = Attempt(BOARD_B, NODE_ID, str(uuid.uuid4()), str(uuid.uuid4()), 1)
        node.ledger.dispatch(older, older.fact() | {"requestSha256": "a" * 64}, draining=node.draining)
        for _ in range(101):
            newer = Attempt(BOARD_B, NODE_ID, str(uuid.uuid4()), str(uuid.uuid4()), 1)
            node.ledger.cancel(newer, {"reason": "test"})
        visible = node.list_inbound_attempts(limit=1)
        self.assertEqual(len(visible), 2)
        self.assertEqual(visible[0]["attemptId"], older.attempt_id)
        self.assertFalse(visible[0]["stopped"])


if __name__ == "__main__":
    unittest.main()
