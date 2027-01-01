"""ADR-038 fault injection across the Blackboard, Nodes, and execution roots."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
from threading import Barrier
from types import SimpleNamespace
import sqlite3
import subprocess
import sys
import tarfile
import unittest
import uuid
from unittest.mock import patch

import c_two as cc
import psutil

from buddy.node import fixture_codex
from console.test_console import Browser
from fake_executable import make_fake_executable
from protocol.test_c4_relay import bridge, test_binary, until
from support import BoardTestCase

from hey_my_buddy import workspace
from hey_my_buddy.errors import BoardError
from hey_my_buddy.blackboard.store.store import BoardStore
from hey_my_buddy.blackboard.tasks.reclamation import Reclamation
from hey_my_buddy.blackboard.service.execution_scheduler import ExecutionScheduler
from hey_my_buddy.buddy.node.archive import Archives
from hey_my_buddy.buddy.node.daemon import NodeRuntime
from hey_my_buddy.buddy.node.ledger import Attempt
from hey_my_buddy.blackboard.service.node_pool import NodePool
from hey_my_buddy.blackboard.store.db import board_id, local_node_id
from buddy.node.fixture_daemon import configure_peer
from hey_my_buddy.paths import native_path
from hey_my_buddy.private_dirs import ensure_private_dir
from hey_my_buddy.protocol.c4_relay import read_private_json
from hey_my_buddy.protocol.execution import RECEIPT, fsync_json, receipt_reference
from hey_my_buddy.protocol.node_client import NodeClient, NodeEndpoint, NodeTarget, attempt_directory, dispatch_input_path
from hey_my_buddy.protocol.node_control import dispatch_request_digest
from hey_my_buddy.protocol.transport import call_service


class NodeProcess:
    def __init__(self, root, environment, state_arg, client, binding):
        self.root = root
        self.environment = environment
        self.state_arg = state_arg
        self.client = client
        self.binding = binding
        self.child = self.process = self.relay = None

    def start(self):
        (self.root / "record-spawns").touch()
        if self.state_arg == "--remote":
            publication = self.root / "network" / "relay.json"
            publication.unlink(missing_ok=True)
        with (self.root / "matrix-node.log").open("ab") as log:
            self.child = subprocess.Popen(
                [sys.executable, "-m", "buddy.node.fixture_daemon", str(self.root), self.state_arg],
                env=self.environment, stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT)
        if self.state_arg == "--remote":
            relay = until(lambda: read_private_json(publication))
            self.relay = psutil.Process(relay["pid"])

        def info():
            if self.child.poll() is not None:
                raise AssertionError((self.root / "matrix-node.log").read_text(errors="replace"))
            return self.client.call("node_info", self.binding)

        # The Windows c4 mesh can take ~30s to evict a hard-killed peer's
        # half-open QUIC paths before reconverging; give readiness enough headroom.
        self.process = psutil.Process(until(info, timeout=60)["pid"])
        return self

    def stop(self, *, kill=False):
        if self.child is None or self.child.poll() is not None:
            return
        if kill:
            # The Windows venv launcher can be the Popen child while the
            # authoritative PID belongs to its Python process.
            if self.process is not None and self.process.pid != self.child.pid:
                self.process.kill()
                self.process.wait(timeout=15)
            else:
                self.child.kill()
            self.child.wait(timeout=15)
            if self.relay is not None:
                try:
                    self.relay.kill()
                    self.relay.wait(timeout=15)
                except psutil.NoSuchProcess:
                    pass
        else:
            (self.root / "close-fixture").touch()
            if self.child.wait(timeout=15) != 0:
                raise AssertionError((self.root / "matrix-node.log").read_text(errors="replace"))
        self.process = self.relay = None

    @contextmanager
    def offline_runtime(self):
        self.stop()
        with closing(sqlite3.connect(self.root / "board" / "board.sqlite3")) as db:
            local = board_id(db)
        runtime = NodeRuntime(self.root, local_board_id=local)
        runtime._load()
        try:
            yield runtime
        finally:
            runtime.ledger.close()

    def close(self):
        try:
            if self.process is not None:
                try:
                    self.stop()
                finally:
                    self.stop(kill=True)
            else:
                self.stop(kill=True)
        finally:
            self.client.close()

    def observation(self, binding, **expected):
        def matches():
            view = self.client.query_attempt(binding)
            return view if all(view.get(key) == value for key, value in expected.items()) else None

        return until(matches)

    def attempt(self, binding):
        return native_path(attempt_directory(self.root, binding))


class NodeFaultMatrixTests(BoardTestCase):
    def row(self, run):
        with closing(sqlite3.connect(self.directory / "board.sqlite3")) as db:
            db.row_factory = sqlite3.Row
            row = db.execute(
                "SELECT a.*,d.dispatch_state,d.receipt_sha256,d.archive_sha256 FROM attempts a"
                " JOIN attempt_dispatches d USING(attempt_id)"
                " WHERE a.task_id=? ORDER BY a.generation DESC LIMIT 1", (run,),
            ).fetchone()
        return dict(row) if row else {}

    def binding(self, node, run):
        row = until(lambda: self.row(run))
        return node.binding | {"taskId": run, "attemptId": row["attempt_id"], "generation": row["generation"]}

    @staticmethod
    def spawns(attempt):
        return (attempt / "node-spawns").read_text(encoding="utf-8").splitlines()

    def retained(self, binding):
        return native_path(self.directory / "attempts" / binding["taskId"] / binding["attemptId"] / "node-result")

    def local_execution(self, mode):
        board = self.board()
        store = board.store
        root = ensure_private_dir(self.directory / "local-node")
        from types import SimpleNamespace
        with store.db.read() as db:
            identity, node_id = board_id(db), local_node_id(db)
        binding = {"boardId": identity, "nodeId": node_id}
        token = "a" * 64
        fsync_json(root / "node-config.json", {"nodeId": node_id, "nodeName": "fixture", "capacity": 2,
                                              "boards": {identity: token}})
        client = NodeClient(identity, {node_id: NodeTarget(token, lambda: NodeEndpoint.read_local(root / "node.json"))})
        local = SimpleNamespace(client=client, binding=binding, board_id=identity, node_id=node_id, is_local=True)
        node = NodeProcess(root, self.child_environment({"HMB_FAULT_EXECUTION_MODE": mode}),
                           str(self.directory), local.client, local.binding)
        self.addCleanup(node.close)
        node.start()

        task = board.submit_execution(requestId="matrix-receipt", task="Matrix receipt", adapter="command",
                                      cwd=str(self.workdir()), argv=[sys.executable, "-c", "pass"],
                                      expectedSeconds=60)["task"]
        run = task["runId"]
        self.assertIsNotNone(store.admit_execution(task_id=run)["claim"])
        nodes = NodePool(store, local, bridges=None)
        scheduler = ExecutionScheduler(board.service, nodes.local, live_registry=board.live_registry)
        binding = self.binding(node, run)
        attempt = node.attempt(binding)
        self.addCleanup(self.release_local_child, node, binding, attempt)
        return node, store, scheduler, binding, attempt

    def release_local_child(self, node, binding, attempt):
        (node.root / "release-ready").touch()
        files = attempt / "files"
        if files.is_dir():
            (files / "exit").touch()
            (files / "finish").touch()
        if node.child.poll() is not None:
            node.start()
        view = node.client.query_attempt(binding)
        if not view["stopped"] and view["status"] != "unknown":
            node.client.call("cancel_attempt", binding | {"ledgerId": view["ledgerId"], "force": True})
            node.observation(binding, stopped=True)

    def test_fixed_normal_receipt_and_artifact_survive_node_death_before_ready(self):
        node, _store, scheduler, binding, attempt = self.local_execution("artifact-once")
        (node.root / "block-ready").touch()
        scheduler._reconcile()
        until((node.root / "ready-blocked").exists)
        files = attempt / "files"
        receipt = (files / RECEIPT).read_bytes()
        artifact = (files / "artifact.bin").read_bytes()
        self.assertEqual(artifact, b"matrix artifact\x00\xff\n")
        members = read_private_json(files / "archive-members.json")
        self.assertEqual(members["receiptSha256"], sha256(receipt).hexdigest())
        self.assertEqual(members["artifacts"], [{"path": "artifact.bin", "sha256": sha256(artifact).hexdigest()}])
        self.assertFalse((attempt / "archive" / "archive.ready").exists())
        before = self.spawns(attempt)
        self.assertEqual(len(before), 1)
        node.stop(kill=True)
        (node.root / "block-ready").unlink()
        node.start()

        archived = node.observation(binding, status="archived", archiveKind="normal", stopped=True)
        tar = node.client.pull_archive(binding | {"archiveSha256": archived["archiveSha256"]},
                                       self.directory / "recovered.tar")
        with tarfile.open(tar) as archive:
            manifest = json.load(archive.extractfile("manifest.json"))
            member, = [fact for fact in manifest["files"] if fact["path"] == "artifact.bin"]
            self.assertEqual(archive.extractfile("receipt").read(), receipt)
            self.assertEqual(archive.extractfile(member["entry"]).read(), artifact)
        scheduler._reconcile()
        row = self.row(binding["taskId"])
        self.assertEqual((row["execution_state"], row["shutdown_confirmed"], row["cleanup_pending"]),
                         ("finished", 1, 0))
        report = json.loads(row["result_json"])
        self.assertEqual(report["status"], "ok")
        self.assertEqual(self.retained(binding).joinpath(RECEIPT).read_bytes(), receipt)
        self.assertEqual(native_path(Path(report["artifacts"][0]["location"])).read_bytes(), artifact)
        self.assertEqual(self.spawns(attempt), before)

    def test_board_cancels_archived_alive_and_cleans_after_the_holder_stops(self):
        node, store, scheduler, binding, attempt = self.local_execution("hold")
        scheduler._reconcile()
        until((attempt / "files" / "started").exists)
        (attempt / "files" / "finish").touch()
        node.observation(binding, status="archived", archiveKind="normal", stopped=False)
        store.task_cancel({"runId": binding["taskId"], "note": "Cancel after result publication"})
        scheduler._reconcile()

        row = self.row(binding["taskId"])
        self.assertEqual((row["execution_state"], row["shutdown_confirmed"]), ("finalizing", 0))
        cancelled = node.client.query_attempt(binding)
        self.assertTrue(cancelled["cancelRequested"])
        self.assertTrue((attempt / "archive" / "archive.ready").is_file())

        node.observation(binding, status="archived", stopped=True)
        self.assertFalse((attempt / "files" / "exit").exists())
        scheduler._reconcile()
        row = self.row(binding["taskId"])
        self.assertEqual((row["execution_state"], row["shutdown_confirmed"], row["cleanup_pending"]),
                         ("finished", 1, 0))
        self.assertEqual(json.loads(row["result_json"])["status"], "ok")
        self.assertEqual(node.client.query_attempt(binding)["status"], "cleaned")
        self.assertFalse((attempt / "archive" / "result.tar").exists())

    def test_archive_cleanup_retries_after_the_real_node_loses_its_reply(self):
        node, _store, scheduler, binding, attempt = self.local_execution("artifact")
        scheduler._reconcile()
        node.observation(binding, status="archived", stopped=True)
        call_real_node = node.client.call
        cleanup_replies = []

        def lose_first_cleanup_reply(method, fact, **kwargs):
            reply = call_real_node(method, fact, **kwargs)
            if method == "cleanup_archive":
                cleanup_replies.append(reply)
                if len(cleanup_replies) == 1:
                    raise cc.error.CallDeadlineExceeded("Injected cleanup reply loss")
            return reply

        with patch.object(node.client, "call", side_effect=lose_first_cleanup_reply):
            scheduler._reconcile()
            row = self.row(binding["taskId"])
            self.assertEqual((row["execution_state"], row["shutdown_confirmed"], row["cleanup_pending"]),
                             ("finished", 1, 1))
            self.assertEqual(cleanup_replies, [{"accepted": True, "status": "cleaned", "alreadyCleaned": False}])
            self.assertEqual(node.client.query_attempt(binding)["status"], "cleaned")
            for name in ("result.tar", "archive.ready"):
                self.assertFalse((attempt / "archive" / name).exists())

            scheduler._reconcile()
            self.assertEqual(cleanup_replies, [
                {"accepted": True, "status": "cleaned", "alreadyCleaned": False},
                {"accepted": True, "status": "cleaned", "alreadyCleaned": True},
            ])
            self.assertEqual(self.row(binding["taskId"])["cleanup_pending"], 0)
            self.assertEqual(self.row(binding["taskId"])["result_json"], row["result_json"])
            self.assertFalse(scheduler.store.dispatch_snapshots(node.binding["nodeId"]))

    def call(self, operation, **params):
        return call_service(operation, params, state_dir=self.directory)

    def harness(self, name):
        state = self.workdir(name)
        executable = make_fake_executable(state, "codex", source=(
            "from pathlib import Path\nimport sys\n"
            f"sys.path.insert(0, {str(Path(fixture_codex.__file__).parents[2])!r})\n"
            "from buddy.node.fixture_codex import main\n"
            f"main(Path({str(state)!r}))\n"))
        return state, str(executable)

    @contextmanager
    def remote_node(self, *, other_board=False):
        remote_fixture, remote_codex = self.harness("remote-codex")
        local_fixture, local_codex = self.harness("local-codex")
        options = {"HMB_CODEX_CLI": local_codex, "HMB_MAX_CONCURRENT": "4"}
        with bridge(self.directory, test_binary(self)) as mesh, self.daemon(env=options):
            board = self.call("mesh-configure", action="add", network=mesh)
            root = self.directory / "remote"
            init = configure_peer({"stateDir": str(root), "nodeName": "matrix", "boardId": board["boardId"],
                              "network": mesh | {"relayId": "matrix", "seeds": [board["bridges"][0]["seedUrl"]]}})
            second = None
            if other_board:
                other = self.board(directory=ensure_private_dir(self.directory / "other-board"))
                with other.store.db.read() as db:
                    second = configure_peer({"stateDir": str(root), "nodeName": "matrix", "boardId": board_id(db),
                                             "bridgeId": read_private_json(root / "node-config.json")["boards"][board["boardId"]]["bridgeId"]})
            node_id = init["nodeId"]

            def endpoint():
                relay = read_private_json(self.directory / "network" / "bridges" / board["bridgeId"] / "relay.json")
                return NodeEndpoint(node_id, relay["url"], relay["ipcRoot"], init["relayRoute"])

            client = NodeClient(board["boardId"], {node_id: NodeTarget(init["token"], endpoint)}, timeout=5)
            env = self.child_environment({"HMB_CODEX_CLI": remote_codex,
                                          "PATH": str(Path(remote_codex).parent) + os.pathsep + os.environ["PATH"]})
            node = NodeProcess(root, env, "--remote", client, {"boardId": board["boardId"], "nodeId": node_id})
            try:
                node.start()
                self.assertEqual(until(lambda: self.call("node-pair", **init))["trustState"], "active")
                self.set_harness(node_id, client=client, board_id=board["boardId"])
                if second:
                    self.assertNotEqual(init["token"], second["token"])
                    second = NodeClient(second["boardId"], {node_id: NodeTarget(second["token"], endpoint)})
                yield node, remote_fixture, (local_fixture, local_codex), second
            finally:
                for path in (remote_fixture / "release", local_fixture / "release",
                             root / "release-portable-seal", root / "release-stream", root / "release-input"):
                    path.touch()
                if isinstance(second, NodeClient):
                    second.close()
                node.close()

    def set_harness(self, node_id, executable=None, *, client=None, board_id=None):
        if executable is None:
            reply = self.call("capabilities", nodeId=node_id, harness="codex", refresh=True)
            health = next(row for row in reply["harnesses"] if row["harness"] == "codex")
        else:
            health = self.call("harness-set", harness="codex", nodeId=node_id, path=executable)["harness"]
        self.assertEqual(health["status"], "ready", health)
        if executable is None and client is not None:
            snapshot = client.get_catalog_snapshot({"boardId": board_id, "nodeId": node_id})
            changes = [{"harness": item["harness"], "provider": item["provider"],
                        "model": item["model"], "effort": item["effort"], "enabled": True}
                       for item in snapshot["buddies"] if item["harness"] == "codex"]
            self.assertTrue(changes)
            client.set_local_buddy_enabled({"boardId": board_id, "nodeId": node_id, "changes": changes})
            def mirrored_enabled():
                with closing(sqlite3.connect(self.directory / "board.sqlite3")) as db:
                    return db.execute(
                        "SELECT COUNT(*) FROM buddies WHERE node_id=? AND harness='codex' AND enabled=1",
                        (node_id,)).fetchone()[0] > 0
            until(mirrored_enabled)
        else:
            with closing(sqlite3.connect(self.directory / "board.sqlite3")) as db, db:
                db.execute("UPDATE buddies SET enabled=1 WHERE node_id=? AND harness='codex'", (node_id,))

    def submit(self, source, node_id, alias, task, *, model="fixture-model", access="read", git=True):
        return self.call("submit", cwd=str(source), title=task, task=task, macroTaskId="standalone",
                         checkout="worktree" if git else "none", access=access,
                         **({"inputs": []} if git else {}),
                         **({"writeScope": ["."]} if git and access == "write" else {}),
                         expectedSeconds=90, executionTarget=node_id,
                         buddy=f"{alias} / codex / openai / {model} / low")["runId"]

    def source(self):
        source = self.workdir("source")
        (source / "folder-input").write_text("folder evidence", encoding="utf-8")
        workspace._git(source, "init", "-q")
        (source / "tracked.txt").write_bytes(b"base\n")
        (source / ".gitattributes").write_bytes(b"*.txt text eol=lf\n")
        workspace._git(source, "add", ".")
        workspace._git(source, "-c", "user.name=Matrix", "-c", "user.email=matrix@example.test",
                       "commit", "-qm", "Base")
        return source

    def settled(self, run, *, state=None, timeout=60):
        def result():
            row = self.row(run)
            return row if row.get("shutdown_confirmed") and not row["cleanup_pending"] else None

        try:
            row = until(result, timeout=timeout)
        except AssertionError as failure:
            with closing(sqlite3.connect(self.directory / "board.sqlite3")) as db:
                issues = db.execute("SELECT stage,code,message FROM execution_issues").fetchall()
            raise AssertionError((self.row(run), issues)) from failure
        if state:
            view = self.call("get", runId=run)
            self.assertEqual(view["state"], state, view)
        return row

    def test_remote_portable_seal_resumes_after_node_is_killed_during_sealing(self):
        with self.remote_node() as (node, fixture, _local, _other):
            source = self.source()
            (node.root / "block-portable-seal").touch()
            run = self.submit(source, node.binding["nodeId"], "matrix", "MATRIX_EDIT MATRIX_HOLD", access="write")
            until((fixture / "held").exists)
            binding = self.binding(node, run)
            attempt = node.attempt(binding)
            before = self.spawns(attempt)
            self.assertEqual(len(before), 1)
            marker = read_private_json(attempt / "spawn.marker")
            self.assertEqual(marker["attempt"], binding)
            psutil.Process(marker["processIdentity"]["pid"]).kill()
            fixed = until(lambda: read_private_json(node.root / "portable-sealing"))
            self.assertEqual(fixed["attemptId"], binding["attemptId"])
            pending = node.observation(binding, status="sealing", stopped=True)
            self.assertNotIn("archiveSha256", pending)
            self.assertFalse((attempt / "archive" / "archive.ready").exists())
            self.assertEqual(self.row(run)["shutdown_confirmed"], 0)

            node.stop(kill=True)
            (node.root / "block-portable-seal").unlink()
            (node.root / "block-stream").touch()
            node.start()
            archived = node.observation(binding, status="archived", archiveKind="interrupted", stopped=True)
            self.assertEqual(self.row(run)["shutdown_confirmed"], 0)
            (node.root / "release-stream").touch()
            row = self.settled(run, state="failed")
            self.assertEqual(archived["stopReason"], pending["stopReason"])
            self.assertEqual(archived["ledgerId"], pending["ledgerId"])
            self.assertEqual(self.spawns(attempt), before)
            receipt = read_private_json(self.retained(binding) / RECEIPT)
            report = receipt["report"]
            self.assertEqual(report["terminationReason"], "interrupted")
            self.assertEqual(report["result"]["partialWorkspaceSeal"]["kind"], "portable-git-seal.v1")
            self.assertEqual(row["receipt_sha256"], archived["receiptSha256"])
            partial, = [item for item in self.call("get", runId=run)["artifacts"] if item["kind"] == "partial-output"]
            with closing(sqlite3.connect(self.directory / "board.sqlite3")) as db:
                commit, = db.execute("SELECT output_commit FROM workflow_artifacts WHERE artifact_id=?",
                                     (partial["artifactId"],)).fetchone()
            self.assertEqual(commit, fixed["commit"])
            self.assertEqual(workspace._git(source, "show", f"{commit}:tracked.txt"), b"matrix portable edit\n")

    def test_foreign_board_cannot_delete_native_session_or_portable_workspace(self):
        with self.remote_node(other_board=True) as (node, fixture, _local, other):
            source = self.source()
            run = self.submit(source, node.binding["nodeId"], "matrix", "MATRIX_EDIT", access="write")
            row = self.settled(run, state="delivered")
            session = {"harness": "codex", "sessionId": json.loads(row["result_json"])["result"]["sessionId"]}
            owner = node.binding["boardId"]
            with closing(sqlite3.connect(node.root / "node.sqlite3")) as db:
                self.assertEqual(db.execute("SELECT board_id,harness,session_id FROM board_sessions").fetchall(),
                                 [(owner, "codex", session["sessionId"])])
            with closing(sqlite3.connect(node.root / "node.sqlite3")) as db:
                allocation_id, work, cache = db.execute(
                    "SELECT w.allocation_id,w.work_dir,c.path FROM managed_workspaces w JOIN managed_caches c USING(cache_id)"
                    " WHERE w.board_id=?", (owner,)).fetchone()
            checkout = Path(work)
            session_file = fixture / "sessions" / f'{session["sessionId"]}.json'
            session_bytes = session_file.read_bytes()
            refs = workspace._git(cache, "show-ref")
            worktrees = workspace._git(cache, "worktree", "list", "--porcelain")
            self.assertEqual((checkout / "tracked.txt").read_bytes(), b"matrix portable edit\n")

            foreign = node.binding | {"boardId": other.board_id}
            self.assertEqual(other.call("node_info", foreign)["boardId"], other.board_id)
            self.assertEqual(other.call("delete_sessions", foreign | {"sessions": [session]}), {"deleted": []})
            ledger_id = node.client.call("node_info", node.binding)["ledgerId"]
            clean = {"allocationId": allocation_id, "ledgerId": ledger_id}
            self.assertEqual(other.call("cleanup_workspace", foreign | clean), {"accepted": False, "cleaned": False})
            self.assertEqual(session_file.read_bytes(), session_bytes)
            self.assertEqual((checkout / "tracked.txt").read_bytes(), b"matrix portable edit\n")
            self.assertEqual(workspace._git(cache, "show-ref"), refs)
            self.assertEqual(workspace._git(cache, "worktree", "list", "--porcelain"), worktrees)

            self.assertEqual(node.client.call("delete_sessions", node.binding | {"sessions": [session]}, timeout=30),
                             {"deleted": [session]})
            self.assertFalse(session_file.exists())
            self.assertEqual(node.client.call("cleanup_workspace", node.binding | clean),
                             {"accepted": True, "cleaned": True})
            self.assertFalse(checkout.exists())
            self.assertTrue(native_path(Path(cache)).is_dir())
            self.assertEqual(workspace._git(cache, "for-each-ref", "--format=%(refname)",
                                          f"refs/hey-my-buddy/workspaces/{allocation_id}/",
                                          f"refs/hey-my-buddy/inputs/{allocation_id}/"), b"")

    def managed_submit(self, node, source, task, *, kind="scratch", macro_id="standalone", access="write"):
        return self.call("submit", cwd=str(source), title=task, task=task, macroTaskId=macro_id,
                         checkout=kind, access=access, expectedSeconds=90, executionTarget=node.binding["nodeId"],
                         buddy="matrix / codex / openai / fixture-model / low")["runId"]

    def continue_from(self, run, prompt):
        view = self.call("get", runId=run)
        self.call("continue", runId=run, artifactId=view["finalArtifactId"], input=prompt)

    def allocation(self, node, run):
        binding = self.binding(node, run)
        with closing(sqlite3.connect(node.root / "node.sqlite3")) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT w.* FROM managed_workspaces w JOIN dispatches d"
                             " ON w.board_id=d.board_id AND w.allocation_id=d.workspace_id WHERE d.attempt_id=?",
                             (binding["attemptId"],)).fetchone()
        return dict(row)

    def test_v6_scratch_and_macro_reuse_and_keep_physical_paths_off_the_board(self):
        with self.remote_node() as (node, fixture, _local, _other):
            root = self.workdir("remote physical space")
            with node.offline_runtime() as runtime:
                runtime.workspace_root(path=str(root))
            node.start()
            source = self.workdir("local-project")
            macro = self.call("create", cwd=str(source), title="Simulation", goal="Compare two turns")["macroTaskId"]
            for kind, group in (("scratch", "standalone"), ("macro", macro)):
                with self.subTest(kind=kind):
                    run = self.managed_submit(node, source, "MATRIX_MANAGED", kind=kind, macro_id=group)
                    first = self.settled(run, state="delivered")
                    allocation = self.allocation(node, run)
                    work = Path(allocation["work_dir"])
                    self.assertEqual(work.parent.parent, root / "hmb")
                    self.assertEqual((fixture / "managed-cwd").read_text(), str(work))
                    status, = node.client.call("inspect_workspaces", node.binding | {
                        "allocationIds": [allocation["allocation_id"]]})["workspaces"]
                    self.assertEqual((status["state"], status["bytes"]), ("present", len("folder evidence")))
                    self.assertTrue(status["fingerprint"])
                    with closing(sqlite3.connect(self.directory / "board.sqlite3")) as db:
                        self.assertEqual(db.execute(
                            "SELECT node_ledger_id FROM remote_managed_workspaces WHERE workspace_id=?",
                            (allocation["allocation_id"],)).fetchone()[0],
                            node.client.call("node_info", node.binding)["ledgerId"])
                    self.continue_from(run, "MATRIX_MANAGED MATRIX_REUSE")
                    until(lambda: self.row(run).get("attempt_id") != first["attempt_id"] and self.row(run))
                    self.settled(run, state="delivered")
                    self.assertEqual(self.allocation(node, run)["work_dir"], str(work))
                    binding = self.binding(node, run)
                    receipt = (self.retained(binding) / RECEIPT).read_text()
                    self.assertIn("<remote-workspace-root>", receipt)
                    self.assertNotIn(str(root), receipt)
                    self.assertNotIn(str(work), json.dumps(self.call("get", runId=run, includeAudit=True)))
                    self.assertNotIn("workspaceSeal", read_private_json(self.retained(binding) / RECEIPT)["report"]["result"])
                    view = self.call("get", runId=run)
                    self.call("accept", runId=run, artifactId=view["finalArtifactId"], note="Reviewed fixture",
                              notRequired="The fixture produces a summary")

            (fixture / "held").unlink(missing_ok=True)
            paused = self.managed_submit(node, source, "MATRIX_MANAGED MATRIX_REUSE MATRIX_HOLD", kind="macro",
                                         macro_id=macro)
            until((fixture / "held").exists)
            self.assertEqual(self.allocation(node, paused)["work_dir"], str(work))
            self.call("interrupt", runId=paused, note="Stop the active fixture")
            binding = self.binding(node, paused)
            stopped = self.settled(paused, state="interrupted")
            receipt = read_private_json(self.retained(binding) / RECEIPT)["report"]
            self.assertNotIn("partialWorkspaceSeal", receipt["result"])
            self.assertNotIn(str(root), json.dumps(receipt))
            self.assertTrue(stopped["shutdown_confirmed"])
            self.call("cancel", runId=paused, note="Close the stopped fixture")
            self.assertEqual(self.call("get", runId=paused)["state"], "cancelled")

    def test_macro_storage_clear_races_two_reader_upgrades_and_preserves_history(self):
        with self.remote_node() as (node, _fixture, _local, _other):
            source = self.workdir("research")
            macro = self.call("create", cwd=str(source), title="Research", goal="Preserve the results")["macroTaskId"]

            def accept(run):
                view = self.call("get", runId=run)
                self.call("accept", runId=run, artifactId=view["finalArtifactId"], note="Reviewed fixture",
                          notRequired="Fixed summary")
                return view["finalArtifactId"]

            seed = self.managed_submit(node, source, "MATRIX_MANAGED seed", kind="macro", macro_id=macro)
            self.settled(seed, state="delivered")
            allocation = self.allocation(node, seed)
            identifier, work = allocation["allocation_id"], Path(allocation["work_dir"])
            result_ids = {seed: accept(seed)}
            first = self.call("storage-plan", macroTaskId=macro)
            candidate, = first["candidates"]
            self.assertTrue(candidate["eligible"], candidate)
            self.assertEqual(candidate["workspaceId"], identifier)
            readers = [self.managed_submit(node, source, f"MATRIX_MANAGED MATRIX_REUSE reader {index}",
                                           kind="macro", macro_id=macro, access="read") for index in range(2)]
            for run in readers:
                self.settled(run, state="delivered")
            barrier = Barrier(3)

            def upgrade(run):
                view = self.call("get", runId=run)
                barrier.wait(timeout=10)
                try:
                    self.call("continue", runId=run, artifactId=view["finalArtifactId"],
                              input="Upgrade the reader", access="write")
                except BoardError as error:
                    return error.code
                return "unexpected-success"

            def clear():
                barrier.wait(timeout=10)
                blocked = self.call("storage-plan", macroTaskId=macro)
                attempted = self.call("storage-apply", planId=first["planId"], commandId="blocked", confirm=True)
                return blocked["candidates"][0], attempted["skipped"][0]

            with ThreadPoolExecutor(max_workers=3) as pool:
                upgrades = [pool.submit(upgrade, run) for run in readers]
                cleared = pool.submit(clear)
                self.assertEqual([future.result(timeout=30) for future in upgrades], ["PREPARATION_CONFLICT"] * 2)
                blocked, skipped = cleared.result(timeout=30)
            self.assertFalse(blocked["eligible"])
            for row in (blocked, skipped):
                self.assertEqual(set(row["reasons"]), {"nonterminal-micro-tasks", "workspace-reservations-held"})
            with closing(sqlite3.connect(self.directory / "board.sqlite3")) as db:
                self.assertEqual(db.execute("SELECT access FROM workspace_reservations"
                                            " WHERE workspace_id=? AND state='held'", (identifier,)).fetchall(),
                                 [("read",), ("read",)])
            self.assertTrue(work.exists())
            result_ids.update((run, accept(run)) for run in readers)
            timeline = self.call("macro_task_timeline", macroTaskId=macro)
            plan = self.call("storage-plan", macroTaskId=macro, nodeId=node.binding["nodeId"])
            candidate, = plan["candidates"]
            self.assertTrue(candidate["eligible"], candidate)
            self.assertNotIn("path", candidate)
            self.assertNotIn("macroTitle", candidate)
            params = dict(planId=plan["planId"], commandId="clear-research", confirm=True)
            removed = self.call("storage-apply", **params)
            self.assertEqual(removed["removedBytes"], len("folder evidence"))
            self.assertEqual(self.call("storage-apply", **params), removed)
            self.assertFalse(work.exists())
            after = self.call("macro_task_timeline", macroTaskId=macro)
            for key in ("macroTask", "rows", "spans", "events"):
                self.assertEqual(after[key], timeline[key])
            for run, artifact_id in result_ids.items():
                self.assertEqual(self.call("get", runId=run)["finalArtifactId"], artifact_id)
            new = self.managed_submit(node, source, "MATRIX_MANAGED fresh", kind="macro", macro_id=macro)
            self.settled(new, state="delivered")
            new_allocation = self.allocation(node, new)
            self.assertNotEqual(new_allocation["allocation_id"], identifier)
            accept(new)
            new_work = Path(new_allocation["work_dir"])
            moved = self.directory / "moved-workspace"
            new_work.rename(moved)
            missing = self.call("storage-plan", macroTaskId=macro)
            candidate, = missing["candidates"]
            self.assertTrue(candidate["eligible"] and candidate["missingAtPath"], candidate)
            moved.rename(new_work)
            refused = self.call("storage-apply", planId=missing["planId"], commandId="restored", confirm=True)
            self.assertEqual(refused["skipped"][0]["reasons"], ["workspace-changed-replan"])
            self.assertEqual(self.allocation(node, new)["state"], "active")
            self.assertEqual((new_work / "folder-input").read_text(), "folder evidence")
            self.assertEqual(self.call("storage-plan", macroTaskId=macro)["candidates"][0]["state"], "active")
            new_work.rename(moved)
            missing = self.call("storage-plan", macroTaskId=macro)
            removed = self.call("storage-apply", planId=missing["planId"], commandId="missing", confirm=True)
            self.assertEqual(removed["removedBytes"], 0)
            self.assertTrue(removed["removed"][0]["missingAtPath"])
            self.assertFalse(new_work.parent.exists())
            self.assertTrue(moved.is_dir())

    def test_scratches_reclaim_and_offline_macro_deletion_resumes(self):
        with self.remote_node() as (node, _fixture, _local, _other):
            source = self.workdir("disposable-research")
            macro = self.call("create", cwd=str(source), title="Disposable", goal="Remove all work")["macroTaskId"]
            scratch_paths = []
            for accept in (True, False):
                run = self.managed_submit(node, source, f"MATRIX_MANAGED scratch {accept}")
                self.settled(run, state="delivered")
                scratch_paths.append(Path(self.allocation(node, run)["work_dir"]))
                params = dict(runId=run, note="Settled fixture", artifactId=self.call("get", runId=run)["finalArtifactId"])
                if accept:
                    self.call("accept", **params, notRequired="Fixed summary")
                else:
                    self.call("cancel", **params)
            run = self.managed_submit(node, source, "MATRIX_MANAGED disposable macro", kind="macro", macro_id=macro)
            self.settled(run, state="delivered")
            macro_work = Path(self.allocation(node, run)["work_dir"])
            self.call("accept", runId=run, artifactId=self.call("get", runId=run)["finalArtifactId"],
                      note="Reviewed", notRequired="Fixed summary")

            # Drive one maintenance pass on the private board without waiting
            # for its minute-long timer. The same real Node serves the RPCs.
            store = BoardStore(self.directory)
            try:
                handle = SimpleNamespace(call=lambda method, **fields: node.client.call(method, node.binding | fields))
                store.node_pool = SimpleNamespace(get=lambda _: handle)
                Reclamation(store).run()
            finally:
                store.db.close()
            self.assertFalse(any(path.exists() for path in scratch_paths))
            self.assertTrue(macro_work.exists())

            browser = Browser(self.call("console", action="open")["url"])
            csrf = browser.bootstrap()["csrfToken"]

            def command(method, params):
                status, _, raw = browser.command(method, params, csrf=csrf)
                self.assertEqual(status, 200, raw)
                return json.loads(raw)["result"]

            preview = command("macro_task_deletion_preview", {"macroTaskId": macro})
            self.assertEqual(preview["scope"]["checkouts"], 1)
            node.stop()
            global_plan = self.call("storage-plan")
            listed, = [row for row in global_plan["candidates"] if row["category"] == "remote-workspaces"]
            self.assertFalse(listed["eligible"])
            params = {"macroTaskId": macro, "microTaskCount": 1, "confirm": True}
            pending = command("macro_task_delete", params)
            self.assertEqual(pending["state"], "deleting", pending)
            self.assertTrue(pending["failures"])
            self.assertTrue(macro_work.exists())
            with closing(sqlite3.connect(self.directory / "board.sqlite3")) as db:
                self.assertEqual(db.execute("SELECT state FROM remote_managed_workspaces WHERE macro_task_id=?",
                                            (macro,)).fetchone()[0], "clearing")
            node.start()
            removed = until(lambda: (result if (result := command("macro_task_delete", params))["state"] == "deleted"
                                     else None), timeout=60)
            self.assertEqual(removed["deletionId"], pending["deletionId"])
            self.assertFalse(macro_work.exists())

    def test_revoked_inbound_archive_survives_local_cleanup_and_repair_fences_old_plan(self):
        board = self.board()
        with board.store.db.read() as db:
            node_id, local_board_id = local_node_id(db), board_id(db)
        root = ensure_private_dir(board.directory / "local-node")
        runtime = NodeRuntime(root, local_board_id=local_board_id,
                              node_identity={"nodeId": node_id, "nodeName": "Fixture node", "capacity": 1})
        runtime._load()
        self.addCleanup(runtime.ledger.close)
        runtime.archives = Archives(root, runtime.ledger, local_board_id=local_board_id)
        board.store.local_node = runtime
        peer = str(uuid.uuid4())
        grant = {"boardId": peer, "peerNodeId": str(uuid.uuid4()), "peerNodeName": "Fixture peer",
                 "token": "a" * 64, "bridgeId": str(uuid.uuid4()), "pairedAt": board.store.now(), "state": "active"}
        runtime.grant_inbound(grant)
        external = self.workdir("external-research")
        runtime.workspace_root(path=str(external))
        identifier, other_id = "ws-" + "6" * 32, "ws-" + "7" * 32
        work, other_work = [runtime.workspaces.allocation(runtime.attempt_state(peer), peer, allocation,
                                                          "scratch", "Peer project", "Keep")
                            for allocation in (identifier, other_id)]
        for path in (work, other_work):
            (path / "evidence.txt").write_bytes(b"research evidence")
        key = Attempt(peer, node_id, str(uuid.uuid4()), str(uuid.uuid4()), 1)
        fact = key.fact() | {"allocationId": identifier, "requestSha256": "a" * 64}
        self.assertEqual(runtime.ledger.dispatch(key, fact, draining=runtime.draining)["status"], "accepted")
        runtime.ledger.progress(key, {"identityConfirmed": True})
        files = ensure_private_dir(key.directory(root) / "files")
        fsync_json(files / RECEIPT, {"version": 2, "taskId": key.task_id, "attemptId": key.attempt_id,
                                    "generation": key.generation, "createdAt": board.store.now(),
                                    "report": {"status": "ok", "result": {}}})
        runtime.archives.submit(key, receipt_reference(files), [])
        runtime.archives.observe_stop(key, "identity-absent", 0)
        archive = key.directory(root) / "archive" / "result.tar"
        sealed = archive.read_bytes()
        self.assertEqual(runtime.revoke_inbound(peer)["state"], "draining-revoked")
        planned = board.call("storage_plan", {})
        self.assertEqual({row["workspaceId"] for row in planned["candidates"] if row["category"] == "inbound-workspaces"},
                         {identifier, other_id})
        detached = external / "detached"
        (external / "hmb").rename(detached)
        try:
            observed, = runtime.workspaces.inspect(peer, [identifier])
            self.assertEqual((observed["state"], observed["bytes"], observed["missingAtPath"]),
                             ("unmounted", None, False))
            refused = board.call("storage_apply", {"planId": planned["planId"], "commandId": "unmounted",
                                                    "confirm": True})
            self.assertEqual(refused["removedBytes"], 0)
            self.assertIn("candidate-changed", {reason for row in refused["skipped"] for reason in row["reasons"]})
            self.assertEqual(archive.read_bytes(), sealed)
        finally:
            detached.rename(external / "hmb")
        before_pair = board.call("storage_plan", {})
        candidate = next(row for row in before_pair["candidates"] if row.get("workspaceId") == identifier)
        cleaned = runtime.cleanup_inbound_workspace(peer, identifier, candidate["ledgerId"],
                                                    candidate["authorizationEpoch"])
        self.assertEqual(cleaned, {"accepted": True, "cleaned": True})
        self.assertFalse(work.exists())
        self.assertEqual(archive.read_bytes(), sealed)
        observed = runtime.control.query_attempt.operation(runtime.control, key.fact())
        runtime.control.cleanup_archive.operation(runtime.control, key.fact() | {"archiveSha256": observed["archiveSha256"]})
        runtime.grant_inbound(grant | {"token": "b" * 64})
        runtime.revoke_inbound(peer)

        stale = board.call("storage_apply", {"planId": before_pair["planId"], "commandId": "stale-after-pair",
                                              "confirm": True})
        self.assertEqual(stale["removedBytes"], 0)
        self.assertTrue(other_work.exists())
        fresh = board.call("storage_plan", {})
        board.call("storage_apply", {"planId": fresh["planId"], "commandId": "fresh-after-pair", "confirm": True})
        self.assertFalse(other_work.exists())

    def test_zero_object_bundle_keeps_old_cache_and_worktree_when_root_changes(self):
        with self.remote_node() as (node, fixture, _local, _other):
            original_root = self.workdir("old-root")
            next_root = self.workdir("next-root")
            with node.offline_runtime() as runtime:
                runtime.workspace_root(path=str(original_root))
            node.start()
            source = self.source()
            run = self.submit(source, node.binding["nodeId"], "matrix", "Cache seed")
            first = self.settled(run, state="delivered")
            original = self.allocation(node, run)
            with closing(sqlite3.connect(node.root / "node.sqlite3")) as db:
                old_cache, = db.execute("SELECT path FROM managed_caches WHERE cache_id=?",
                                        (original["cache_id"],)).fetchone()
            work = Path(original["work_dir"])
            lock = "hey-my-buddy:" + original["allocation_id"]
            self.assertEqual(workspace._worktree_record(old_cache, work)["locked"], lock)
            (node.root / "block-input").touch()
            self.continue_from(run, "Continue with the exact cached commit")
            until(lambda: self.row(run).get("attempt_id") != first["attempt_id"] and self.row(run))
            until((node.root / "input-blocked").exists)
            binding = self.binding(node, run)
            package = dispatch_input_path(self.directory / "dispatch-inputs", binding, portable=True)
            with tarfile.open(native_path(package)) as archive:
                meta = json.load(archive.extractfile("execution-input.json"))["workspaceBundle"]
                bundled = archive.extractfile("workspace.bundle").read()
            self.assertEqual(meta["cacheId"], original["cache_id"])
            self.assertEqual(meta["allocationId"], original["allocation_id"])
            self.assertNotEqual(meta["workspaceId"], original["allocation_id"])
            self.assertEqual(bundled.split(b"\n\n", 1)[1],
                             workspace._git(source, "pack-objects", "--stdout", data=b""))
            node.stop(kill=True)
            with node.offline_runtime() as runtime:
                runtime.workspace_root(path=str(next_root))
            (node.root / "block-input").unlink()
            node.start()
            self.settled(run, state="delivered")
            continued = self.allocation(node, run)
            self.assertEqual((continued["cache_id"], continued["work_dir"]), (original["cache_id"], str(work)))
            self.assertEqual(workspace._worktree_record(old_cache, work)["locked"], lock)

            new_run = self.submit(source, node.binding["nodeId"], "matrix", "New physical allocation")
            self.settled(new_run, state="delivered")
            new = self.allocation(node, new_run)
            self.assertEqual(Path(new["work_dir"]).parent.parent, next_root / "hmb")
            self.assertNotEqual(new["cache_id"], original["cache_id"])
            token = node.client.call("node_info", node.binding)["ledgerId"]
            with closing(sqlite3.connect(node.root / "node.sqlite3")) as db:
                turns = db.execute("SELECT workspace_id FROM managed_workspace_turns WHERE board_id=? AND allocation_id=?",
                                   (node.binding["boardId"], original["allocation_id"])).fetchall()
            private = [node.root / "boards" / node.binding["boardId"] / "workspaces" / row[0] for row in turns]
            self.assertEqual(len(private), 2)
            self.assertTrue(all(path.is_dir() for path in private))
            archive = ensure_private_dir(node.attempt(binding) / "archive") / "preserved"
            archive.write_text("preserved archive evidence")
            cleaned = node.client.call("cleanup_workspace", node.binding | {
                "allocationId": original["allocation_id"], "ledgerId": token})
            self.assertEqual(cleaned, {"accepted": True, "cleaned": True})
            self.assertFalse(any(path.exists() for path in private))
            self.assertFalse(work.parent.exists())
            self.assertEqual(archive.read_text(), "preserved archive evidence")
            with node.offline_runtime() as runtime:
                self.assertTrue(runtime.cleanup_old_cache(node.binding["boardId"], original["cache_id"], token))
            self.assertFalse(Path(old_cache).exists())
            self.assertTrue(Path(new["work_dir"]).exists())

    def test_accepted_download_fences_cleanup_and_retirement_survives_replay(self):
        with self.remote_node() as (node, _fixture, _local, _other):
            source = self.workdir("fence-project")
            (node.root / "block-input").touch()
            run = self.managed_submit(node, source, "MATRIX_MANAGED")
            until((node.root / "input-blocked").exists)
            binding = self.binding(node, run)
            with closing(sqlite3.connect(node.root / "node.sqlite3")) as db:
                allocation, launch = db.execute("SELECT workspace_id,launch FROM dispatches WHERE attempt_id=?",
                                                (binding["attemptId"],)).fetchone()
            token = node.client.call("node_info", node.binding)["ledgerId"]
            clean = node.binding | {"allocationId": allocation, "ledgerId": token}
            self.assertEqual(node.client.call("cleanup_workspace", clean), {"accepted": False, "cleaned": False})
            self.assertEqual(node.client.query_attempt(binding)["status"], "accepted")
            (node.root / "release-input").touch()
            (node.root / "block-input").unlink()
            self.settled(run, state="delivered")
            work = Path(self.allocation(node, run)["work_dir"])
            with self.assertRaises(cc.error.ResourceExecutionError) as wrong_ledger:
                node.client.call("cleanup_workspace", clean | {"ledgerId": str(uuid.uuid4())})
            self.assertEqual(wrong_ledger.exception.details["error_code"], "NODE_LEDGER_MISMATCH")
            self.assertTrue(work.is_dir())
            node.client.call("cleanup_workspace", clean)  # The caller loses this confirmation.
            node.stop()
            node.start()
            self.assertEqual(node.client.call("cleanup_workspace", clean), {"accepted": True, "cleaned": True})
            self.assertFalse(work.exists())
            old = json.loads(launch)
            self.assertEqual(node.client.dispatch_attempt(old)["status"], "cleaned")
            forged = old | {"attemptId": str(uuid.uuid4()), "generation": old["generation"] + 1}
            forged["requestSha256"] = dispatch_request_digest(forged)
            self.assertEqual(node.client.dispatch_attempt(forged)["errorCode"], "NODE_WORKSPACE_RETIRED")
            fresh = self.managed_submit(node, source, "MATRIX_MANAGED fresh allocation")
            self.settled(fresh, state="delivered")
            self.assertNotEqual(self.allocation(node, fresh)["allocation_id"], allocation)
            self.assertFalse(work.exists())

    def test_retired_macro_dispatch_settles_and_repairs_the_allocation_binding(self):
        with self.remote_node() as (node, _fixture, _local, _other):
            source = self.workdir("retired-macro")
            macro = self.call("create", cwd=str(source), title="Retired", goal="Reuse after re-pair")["macroTaskId"]
            seed = self.managed_submit(node, source, "MATRIX_MANAGED seed", kind="macro", macro_id=macro)
            self.settled(seed, state="delivered")
            self.call("accept", runId=seed, artifactId=self.call("get", runId=seed)["finalArtifactId"],
                      note="Reviewed", notRequired="Fixed summary")
            allocation = self.allocation(node, seed)
            with node.offline_runtime() as runtime:
                peer = node.binding["boardId"]
                grant = {"boardId": peer, **runtime._configuration()["boards"][peer]}
                runtime.revoke_inbound(peer)
                item, = runtime.inbound_workspace_leftovers()["workspaces"]
                outcome = runtime.cleanup_inbound_workspace(
                    peer, item["allocationId"], runtime.ledger.ledger_id, item["authorizationEpoch"])
                self.assertEqual(outcome, {"accepted": True, "cleaned": True})
                runtime.grant_inbound(grant)
            node.start()

            refused = self.managed_submit(node, source, "MATRIX_MANAGED refused", kind="macro", macro_id=macro)
            row = self.settled(refused, state="failed")
            self.assertEqual(row["dispatch_state"], "pending-unstarted")
            binding = self.binding(node, refused)
            self.assertEqual(node.client.query_attempt(binding)["status"], "unknown")
            self.assertFalse(dispatch_input_path(self.directory / "dispatch-inputs", binding, portable=True).exists())
            with closing(sqlite3.connect(self.directory / "board.sqlite3")) as db:
                self.assertEqual(db.execute("SELECT state FROM remote_managed_workspaces WHERE workspace_id=?",
                                            (allocation["allocation_id"],)).fetchone()[0], "cleaned")
                self.assertEqual(db.execute("SELECT evidence_kind FROM attempt_shutdown_evidence WHERE attempt_id=?",
                                            (row["attempt_id"],)).fetchone()[0], "board-input-not-dispatched")
            replacement = self.managed_submit(node, source, "MATRIX_MANAGED replacement", kind="macro", macro_id=macro)
            self.settled(replacement, state="delivered")
            self.assertNotEqual(self.allocation(node, replacement)["allocation_id"], allocation["allocation_id"])

    def test_cancelled_before_download_retires_only_the_proven_allocation(self):
        with self.remote_node() as (node, _fixture, _local, _other):
            ledger_id = node.client.call("node_info", node.binding)["ledgerId"]
            workspaces = node.root / "boards" / node.binding["boardId"] / "workspaces"

            def cancel_at_download(allocation_id):
                blocked = node.root / "block-input"
                reached = node.root / "input-blocked"
                release = node.root / "release-input"
                reached.unlink(missing_ok=True)
                release.unlink(missing_ok=True)
                blocked.touch()
                binding = node.binding | {"taskId": str(uuid.uuid4()), "attemptId": str(uuid.uuid4()), "generation": 1}
                launch = binding | {"allocationId": allocation_id, "ledgerId": ledger_id,
                                    "executionInput": {"sha256": "0" * 64, "sizeBytes": 1}}
                launch["requestSha256"] = dispatch_request_digest(launch)
                self.assertEqual(node.client.dispatch_attempt(launch)["status"], "accepted")
                until(reached.exists)
                cleanup = node.binding | {"allocationId": allocation_id, "ledgerId": ledger_id}
                self.assertEqual(node.client.call("cleanup_workspace", cleanup), {"accepted": False, "cleaned": False})
                node.client.call("cancel_attempt", binding | {"ledgerId": ledger_id, "force": True})
                blocked.unlink()
                release.touch()
                node.observation(binding, stopped=True, status="tombstoned", stopReason="spawn-not-started")
                self.assertFalse((node.attempt(binding) / "spawn.intent").exists())
                return launch, cleanup

            allocation = "ws-" + uuid.uuid4().hex
            launch, cleanup = cancel_at_download(allocation)
            self.assertFalse(workspaces.exists())
            observed, = node.client.call("inspect_workspaces", node.binding | {"allocationIds": [allocation]})["workspaces"]
            self.assertEqual((observed["state"], observed["missingAtPath"], observed["bytes"]), ("missing", True, 0))
            self.assertEqual(node.client.call("cleanup_workspace", cleanup), {"accepted": True, "cleaned": True})
            node.stop()
            node.start()
            self.assertEqual(node.client.call("cleanup_workspace", cleanup), {"accepted": True, "cleaned": True})
            result, = node.client.call("inspect_workspaces", node.binding | {"allocationIds": [allocation]})["workspaces"]
            self.assertEqual((result["state"], result["missingAtPath"], result["bytes"]), ("missing", True, None))
            self.assertEqual(node.client.dispatch_attempt(launch)["status"], "tombstoned")
            late = launch | {"attemptId": str(uuid.uuid4()), "generation": 2}
            late["requestSha256"] = dispatch_request_digest(late)
            self.assertEqual(node.client.dispatch_attempt(late)["errorCode"], "NODE_WORKSPACE_RETIRED")
            self.assertFalse(workspaces.exists())

            legacy = "ws-" + uuid.uuid4().hex
            request = ensure_private_dir(workspaces / legacy) / "request.json"
            fsync_json(request, {"allocationId": legacy})
            original = native_path(request).read_bytes()
            _, legacy_cleanup = cancel_at_download(legacy)
            observed, = node.client.call("inspect_workspaces", node.binding | {"allocationIds": [legacy]})["workspaces"]
            self.assertEqual(observed["state"], "unknown")
            self.assertEqual(node.client.call("cleanup_workspace", legacy_cleanup), {"accepted": False, "cleaned": False})
            self.assertEqual(native_path(request).read_bytes(), original)

    def test_macro_storage_clears_an_admitted_allocation_without_a_directory(self):
        with self.remote_node() as (node, _fixture, _local, _other):
            source = self.workdir("unmaterialized")
            macro = self.call("create", cwd=str(source), title="No checkout", goal="Clear after stop")["macroTaskId"]
            blocked, release = node.root / "block-input", node.root / "release-input"
            blocked.touch()
            run = self.managed_submit(node, source, "MATRIX_MANAGED", kind="macro", macro_id=macro)
            until((node.root / "input-blocked").exists)
            binding = self.binding(node, run)
            self.call("interrupt", runId=run, note="Stop before materialization")
            until(lambda: node.client.query_attempt(binding).get("cancelRequested"))
            blocked.unlink()
            release.touch()
            row = self.settled(run, state="interrupted")
            self.call("cancel", runId=run, note="Close the stopped execution")
            with closing(sqlite3.connect(self.directory / "board.sqlite3")) as db:
                detail, = db.execute("SELECT detail_json FROM attempt_shutdown_evidence WHERE attempt_id=?",
                                     (row["attempt_id"],)).fetchone()
            self.assertEqual(json.loads(detail)["execution"], "spawn-not-started")
            plan = self.call("storage-plan", macroTaskId=macro)
            candidate, = plan["candidates"]
            self.assertEqual((candidate["eligible"], candidate["neverDispatched"], candidate["bytes"],
                              candidate["missingAtPath"]), (True, False, 0, True))
            result = self.call("storage-apply", planId=plan["planId"], commandId="unmaterialized", confirm=True)
            self.assertEqual(result["removedBytes"], 0)
            self.assertEqual(result["removed"][0]["workspaceId"], candidate["workspaceId"])

    def test_offline_remote_holds_only_its_shared_concurrency_group(self):
        with self.remote_node() as (node, fixture, (_local_state, executable), _other):
            remote = node.binding["nodeId"]
            with closing(sqlite3.connect(self.directory / "board.sqlite3")) as db:
                local, alias = db.execute(
                    "SELECT node_id,COALESCE(alias, node_name) FROM execution_nodes WHERE is_local=1").fetchone()
            self.set_harness(local, executable)
            with closing(sqlite3.connect(self.directory / "board.sqlite3")) as db, db:
                groups = {(node_id, model): group for node_id, model, group in db.execute(
                    "SELECT node_id,model,concurrency_group_id FROM model_services"
                    " WHERE harness='codex' AND provider='openai'")}
                shared = groups[remote, "fixture-model"]
                distinct = groups[local, "other-model"]
                self.assertEqual(groups[local, "fixture-model"], shared)
                self.assertNotEqual(distinct, shared)
                db.executemany("UPDATE concurrency_groups SET concurrency_limit=1 WHERE group_id=?",
                               [(shared,), (distinct,)])

            source = self.source()
            running = self.submit(source, remote, "matrix", "MATRIX_HOLD")
            until((fixture / "held").exists)
            binding = self.binding(node, running)
            attempt = node.attempt(binding)
            before = self.spawns(attempt)
            self.assertEqual(len(before), 1)
            node.stop()
            until(lambda: self.row(running).get("execution_state") == "uncertain")
            self.assertEqual(self.row(running)["shutdown_confirmed"], 0)

            blocked = self.submit(source, local, alias, "Shared local quota", git=False)
            until(lambda: self.call("get", runId=blocked)["queueReason"] == "model-capacity")
            independent = self.submit(source, local, alias, "Distinct local quota", model="other-model", git=False)
            self.settled(independent, state="delivered", timeout=25)
            queued = self.call("get", runId=blocked)
            self.assertEqual(queued["status"], "queued")
            self.assertEqual(queued["queueReason"], "model-capacity")
            self.assertEqual(self.row(blocked), {})
            self.assertEqual(self.row(running)["shutdown_confirmed"], 0)

            node.start()
            (fixture / "release").touch()
            self.settled(running, state="delivered")
            self.assertEqual(self.spawns(attempt), before)
            self.settled(blocked, state="delivered")


if __name__ == "__main__":
    unittest.main()
