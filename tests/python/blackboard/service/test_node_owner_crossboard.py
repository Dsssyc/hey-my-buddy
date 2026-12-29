"""ADR-039 node-owner stops across two real private boards and the c4 mesh."""
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time

from fake_executable import make_fake_executable
from protocol.test_c4_relay import bridge, test_binary, until
from support import BoardTestCase, _child_environment, write_catalog_fixture

from hey_my_buddy import workspace
from hey_my_buddy.protocol.c4_relay import node_credential_path, read_private_json, write_private_json
from hey_my_buddy.protocol.node_client import NodeClient, NodeEndpoint, NodeTarget, attempt_directory
from hey_my_buddy.protocol.transport import call_service
from buddy.node.fixture_daemon import configure_peer
from buddy.node import fixture_codex
from hey_my_buddy.errors import BoardError


class NodeOwnerCrossBoardTests(BoardTestCase):
    def call(self, root, method, **params):
        if root != self.directory:
            # C-Two fixes the local IPC domain on first use in a process.
            # Each board gets its own client process, as it does in production.
            script = ("import json,sys\n"
                      "from hey_my_buddy.protocol.transport import call_service\n"
                      "request=json.load(sys.stdin)\n"
                      "print(json.dumps(call_service(request['method'],request['params'],state_dir=request['root'])))\n")
            child = subprocess.run([sys.executable, "-c", script],
                                   input=json.dumps({"root": str(root), "method": method, "params": params}),
                                   text=True, capture_output=True, timeout=20, env=_child_environment(root))
            if child.returncode:
                raise BoardError("SERVICE_UNAVAILABLE", child.stderr[-1000:] or "Private peer call failed")
            return json.loads(child.stdout)
        return call_service(method, params, state_dir=root)

    @contextmanager
    def owner_daemon(self, root, executable):
        catalog = write_catalog_fixture(root)
        fixture = Path(__file__).parent / "fixtures" / "daemon_node_owner.py"
        environment = _child_environment(root, {"HMB_MODEL_CATALOG_FILE": str(catalog),
                                                "HMB_CODEX_CLI": executable,
                                                "PATH": str(Path(executable).parent) + os.pathsep + os.environ["PATH"]})
        log = (root / "owner-daemon.log").open("ab")
        process = subprocess.Popen([sys.executable, str(fixture)], env=environment,
                                   stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True)
        self.children = getattr(self, "children", [])
        self.children.append(process)
        try:
            until(lambda: self.call(root, "health") if process.poll() is None else
                  self.fail((root / "owner-daemon.log").read_text(errors="replace")[-3000:]), timeout=35)
            yield process
        finally:
            for marker in ("hold-prepared-input", "hold-result-return"):
                (root / "local-node" / marker).unlink(missing_ok=True)
            (self.directory / "owner-native" / "release").touch()
            try:
                inbound = self.call(root, "inbound-list")["attempts"]
                for attempt in inbound:
                    if not attempt["stopped"]:
                        binding = {key: attempt[key] for key in (
                            "boardId", "nodeId", "taskId", "attemptId", "generation")}
                        self.owner_stop(root, binding, attempt["ledgerId"])
                deadline = time.monotonic() + 35
                while True:
                    stopped = self.call(root, "stop", drainSeconds=0)
                    if stopped["stopped"]:
                        break
                    if time.monotonic() >= deadline:
                        raise AssertionError(f"Private owner did not drain: {stopped}")
                    time.sleep(.2)
            finally:
                if process.poll() is None:
                    process.terminate()
                try:
                    process.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
                log.close()

    @contextmanager
    def pair(self):
        owner = self.workdir("owner-board")
        native = self.workdir("owner-native")
        source = (
            "from pathlib import Path\nimport sys\n"
            f"sys.path.insert(0, {str(Path(fixture_codex.__file__).parents[2])!r})\n"
            "from buddy.node.fixture_codex import main\n"
            f"main(Path({str(native)!r}))\n"
        )
        executable = str(make_fake_executable(self.workdir("owner-bin"), "codex", source=source))
        with bridge(self.directory, test_binary(self)) as mesh, self.daemon(), self.owner_daemon(owner, executable):
            origin_network = self.call(self.directory, "mesh-configure", action="add", network=mesh)
            owner_network = self.call(owner, "mesh-configure", action="add", network=mesh | {
                "seeds": [origin_network["bridges"][0]["seedUrl"]]})
            peer = self.grant_peer(owner, origin_network["boardId"], owner_network["bridgeId"])
            paired = until(lambda: self.call(self.directory, "node-pair", **peer), timeout=35)
            node_id = peer["nodeId"]
            self.assertEqual(paired["trustState"], "active")
            capabilities = self.call(self.directory, "capabilities", nodeId=node_id,
                                     harness="codex", refresh=True)
            health = next(item for item in capabilities["harnesses"] if item["harness"] == "codex")
            self.assertEqual(health["status"], "ready", health)
            credentials = read_private_json(node_credential_path(self.directory, node_id))

            def endpoint():
                relay = read_private_json(self.directory / "network" / "bridges" / origin_network["bridgeId"] / "relay.json")
                return NodeEndpoint(node_id, relay["url"], relay["ipcRoot"], peer["relayRoute"])

            client = NodeClient(origin_network["boardId"], {
                node_id: NodeTarget(credentials["token"], endpoint)}, timeout=5)
            try:
                self.enable_remote(peer, origin_network["boardId"], client)
                yield owner, native, peer, client
            finally:
                (native / "release").touch()
                client.close()

    def enable_remote(self, peer, board_id, client):
        node_id = peer["nodeId"]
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

    def submit(self, peer, title="MATRIX_HOLD"):
        source = self.workdir("source")
        workspace._git(source, "init", "-q")
        (source / "folder-input").write_text("folder evidence", encoding="utf-8")
        workspace._git(source, "add", "folder-input")
        workspace._git(source, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                       "commit", "-qm", "Base")
        return self.call(self.directory, "submit", cwd=str(source), title=title, task=title,
                         macroTaskId="standalone", checkout="worktree", inputs=[], access="read", expectedSeconds=90,
                         executionTarget=peer["nodeId"],
                         buddy=f"{peer['nodeName']} / codex / openai / fixture-model / low")["runId"]

    def row(self, run):
        with closing(sqlite3.connect(self.directory / "board.sqlite3")) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT a.*,d.dispatch_state,d.request_sha256,d.receipt_sha256,d.archive_sha256,"
                             "n.ledger_id FROM attempts a JOIN attempt_dispatches d USING(attempt_id)"
                             " JOIN execution_nodes n ON n.node_id=a.node_id"
                             " WHERE a.task_id=? ORDER BY a.generation DESC LIMIT 1", (run,)).fetchone()
            return dict(row) if row else {}

    def binding(self, peer, run):
        row = until(lambda: self.row(run))
        return {"boardId": peer["boardId"], "nodeId": peer["nodeId"], "taskId": run,
                "attemptId": row["attempt_id"], "generation": row["generation"]}

    def owner_stop(self, owner, binding, ledger):
        return self.call(owner, "inbound-stop", **binding, ledgerId=ledger)

    @staticmethod
    def grant_peer(owner, board_id, bridge_id):
        path = owner / "local-node" / "node-config.json"
        config = read_private_json(path)
        config.setdefault("relayRoute", f"hmb-node-{config['nodeId']}")
        write_private_json(path, config)
        return configure_peer({"stateDir": str(owner / "local-node"), "nodeName": "Owner", "boardId": board_id, "bridgeId": bridge_id})

    def settled(self, run, *, status, reason):
        row = until(lambda: value if (value := self.row(run)).get("shutdown_confirmed")
                    and not value["cleanup_pending"] else None, timeout=70)
        result = json.loads(row["result_json"])
        self.assertEqual((result["status"], result["terminationReason"]), (status, reason), row)
        if reason == "node-owner-stop":
            view = self.call(self.directory, "get", runId=run)
            self.assertEqual((view["state"], view["task"]["state"]), ("interrupted", "interrupted"))
            self.assertIn("cancel", view["actions"])
        with closing(sqlite3.connect(self.directory / "board.sqlite3")) as db:
            proof = json.loads(db.execute("SELECT detail_json FROM attempt_shutdown_evidence WHERE attempt_id=?",
                                          (row["attempt_id"],)).fetchone()[0])
        return row, result, proof

    def assert_owner_proof(self, peer, binding, observation, row, proof):
        self.assertEqual({name: proof[name] for name in binding}, binding)
        self.assertEqual(proof["ledgerId"], peer["ledgerId"])
        self.assertEqual(row["ledger_id"], peer["ledgerId"])
        self.assertEqual(proof["stopInitiator"], "node-owner")
        self.assertEqual(proof["terminationReason"], "node-owner-stop")
        self.assertTrue(proof["stopped"])
        if "archiveSha256" in observation:
            self.assertEqual((proof["archiveSha256"], row["archive_sha256"]),
                             (observation["archiveSha256"], observation["archiveSha256"]))
            retained = self.directory / "attempts" / binding["taskId"] / binding["attemptId"] / "node-result"
            manifest = json.loads((retained / "members.json").read_text())
            self.assertEqual(manifest["archive"]["archiveSha256"], observation["archiveSha256"])

    def test_unstarted_owner_tombstone_settles_on_origin(self):
        with self.pair() as (owner, native, peer, client):
            gate = owner / "local-node" / "hold-prepared-input"
            gate.touch()
            run = self.submit(peer, "Owner stops before spawn")
            binding = self.binding(peer, run)
            until((owner / "local-node" / "hold-prepared-input-entered").exists, timeout=40)
            self.assertEqual(client.query_attempt(binding)["status"], "accepted")
            self.owner_stop(owner, binding, peer["ledgerId"])
            gate.unlink()
            observation = until(lambda: value if (value := client.query_attempt(binding))["status"] in ("tombstoned", "cleaned")
                                else None, timeout=40)
            row, _, proof = self.settled(run, status="cancelled", reason="node-owner-stop")
            self.assertEqual(observation["stopReason"], "spawn-not-started")
            self.assertIsNone(row["archive_sha256"])
            self.assertFalse((attempt_directory(owner / "local-node", binding) / "spawn.marker").exists())
            self.assert_owner_proof(peer, binding, observation, row, proof)

    def test_running_owner_stop_imports_bound_interrupted_archive(self):
        with self.pair() as (owner, native, peer, client):
            run = self.submit(peer)
            binding = self.binding(peer, run)
            until((native / "held").exists, timeout=45)
            self.owner_stop(owner, binding, peer["ledgerId"])
            observation = until(lambda: value if (value := client.query_attempt(binding))["status"] in ("archived", "cleaned")
                                and value["stopped"] else None, timeout=45)
            self.assertEqual((observation["archiveKind"], observation["stopInitiator"]),
                             ("interrupted", "node-owner"))
            row, _, proof = self.settled(run, status="cancelled", reason="node-owner-stop")
            self.assert_owner_proof(peer, binding, observation, row, proof)

    def test_archived_alive_keeps_normal_receipt_precedence(self):
        with self.pair() as (owner, native, peer, client):
            gate = owner / "local-node" / "hold-result-return"
            gate.touch()
            run = self.submit(peer, "Complete while owner stop races")
            binding = self.binding(peer, run)
            until((owner / "local-node" / "hold-result-return-entered").exists, timeout=45)
            alive = until(lambda: value if (value := client.query_attempt(binding))["status"] == "archived"
                          and not value["stopped"] else None, timeout=30)
            self.assertEqual(alive["archiveKind"], "normal")
            self.owner_stop(owner, binding, peer["ledgerId"])
            self.assertEqual(self.row(run)["shutdown_confirmed"], 0)
            gate.unlink()
            stopped = until(lambda: value if (value := client.query_attempt(binding))["stopped"] else None,
                            timeout=45)
            row, _, proof = self.settled(run, status="ok", reason="completed")
            self.assertEqual((stopped["archiveKind"], row["receipt_sha256"]),
                             ("normal", alive["receiptSha256"]))
            self.assertEqual(proof["archiveSha256"], alive["archiveSha256"])
            self.assertEqual(row["archive_sha256"], alive["archiveSha256"])

    def test_origin_offline_owner_stop_reconciles_after_restart(self):
        # The owner remains online while its dispatching board leaves the mesh.
        owner = self.workdir("owner-board")
        native = self.workdir("owner-native")
        source = ("from pathlib import Path\nimport sys\n"
                  f"sys.path.insert(0, {str(Path(fixture_codex.__file__).parents[2])!r})\n"
                  "from buddy.node.fixture_codex import main\n"
                  f"main(Path({str(native)!r}))\n")
        executable = str(make_fake_executable(self.workdir("owner-bin"), "codex", source=source))
        with bridge(self.directory, test_binary(self)) as mesh, self.owner_daemon(owner, executable):
            with self.daemon() as origin:
                origin_network = self.call(self.directory, "mesh-configure", action="add", network=mesh)
                owner_network = self.call(owner, "mesh-configure", action="add", network=mesh | {
                    "seeds": [origin_network["bridges"][0]["seedUrl"]]})
                peer = self.grant_peer(owner, origin_network["boardId"], owner_network["bridgeId"])
                until(lambda: self.call(self.directory, "node-pair", **peer), timeout=35)
                health = self.call(self.directory, "capabilities", nodeId=peer["nodeId"],
                                   harness="codex", refresh=True)
                self.assertEqual(next(item for item in health["harnesses"] if item["harness"] == "codex")["status"],
                                 "ready")
                credentials = read_private_json(node_credential_path(self.directory, peer["nodeId"]))

                def endpoint():
                    relay = read_private_json(self.directory / "network" / "bridges" / origin_network["bridgeId"] / "relay.json")
                    return NodeEndpoint(peer["nodeId"], relay["url"], relay["ipcRoot"], peer["relayRoute"])

                client = NodeClient(origin_network["boardId"], {
                    peer["nodeId"]: NodeTarget(credentials["token"], endpoint)}, timeout=5)
                try:
                    self.enable_remote(peer, origin_network["boardId"], client)
                finally:
                    client.close()
                run = self.submit(peer)
                binding = self.binding(peer, run)
                until((native / "held").exists, timeout=45)
                restart = self.call(self.directory, "restart", drainSeconds=0)
                self.assertTrue(restart["restarting"])
                self.assertEqual(origin.wait(timeout=30), 0)
            self.owner_stop(owner, binding, peer["ledgerId"])
            with self.daemon():
                row, _, proof = self.settled(run, status="cancelled", reason="node-owner-stop")
                self.assert_owner_proof(peer, binding, {"archiveSha256": row["archive_sha256"]}, row, proof)

    def test_board_cancel_and_owner_stop_converge_on_one_settlement(self):
        with self.pair() as (owner, native, peer, client):
            run = self.submit(peer)
            binding = self.binding(peer, run)
            until((native / "held").exists, timeout=45)
            barrier = threading.Barrier(3)
            failures = []
            already_settled = []

            with self.assertRaises(BoardError) as active:
                self.call(self.directory, "cancel", runId=run, note="Cannot cancel an active turn")
            self.assertIn(active.exception.code, ("CONFLICT", "SHUTDOWN_UNCONFIRMED"))

            def interrupt_board():
                try:
                    barrier.wait()
                    self.call(self.directory, "interrupt", runId=run, note="Concurrent board interrupt")
                except BoardError as error:
                    if error.code == "CONFLICT":
                        already_settled.append(error)
                    else:
                        failures.append(error)
                except BaseException as error:
                    failures.append(error)

            def stop_owner():
                try:
                    barrier.wait()
                    self.owner_stop(owner, binding, peer["ledgerId"])
                except BaseException as error:
                    failures.append(error)

            threads = [threading.Thread(target=interrupt_board), threading.Thread(target=stop_owner)]
            for thread in threads:
                thread.start()
            barrier.wait()
            for thread in threads:
                thread.join(timeout=30)
                self.assertFalse(thread.is_alive())
            self.assertFalse(failures, failures)
            observation = until(lambda: value if (value := client.query_attempt(binding))["status"] in ("archived", "cleaned")
                                and value["stopped"] else None, timeout=45)
            done = until(lambda: value if (value := self.row(run)).get("shutdown_confirmed")
                         and not value["cleanup_pending"] else None, timeout=70)
            reason = json.loads(done["result_json"])["terminationReason"]
            self.assertIn(reason, ("node-owner-stop", "forced-stop", "grace-expired"))
            row, _, proof = self.settled(run, status="cancelled", reason=reason)
            if already_settled:
                self.assertEqual(self.call(self.directory, "get", runId=run)["state"], "interrupted")
            self.assertEqual({name: proof[name] for name in binding}, binding)
            self.assertEqual((proof["ledgerId"], row["ledger_id"]), (peer["ledgerId"], peer["ledgerId"]))
            self.assertEqual((proof["archiveSha256"], row["archive_sha256"]),
                             (observation["archiveSha256"], observation["archiveSha256"]))
            if reason == "node-owner-stop":
                self.assert_owner_proof(peer, binding, observation, row, proof)
            else:
                self.assertNotEqual(proof["stopInitiator"], "node-owner")


if __name__ == "__main__":
    import unittest
    unittest.main()
