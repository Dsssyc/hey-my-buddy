"""Board and standalone execution node management through a private c4 bridge."""
from hashlib import sha256
from contextlib import nullcontext
import json
import os
from pathlib import Path
import signal
import sqlite3
import stat
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import Mock
import uuid

import c_two as cc
import psutil
from c_two.error import AdmissionDenied

from hey_my_buddy.blackboard.service.execution_scheduler import ExecutionScheduler
from hey_my_buddy.blackboard.service.node_pool import NodePool
from hey_my_buddy.blackboard.service.mesh_pairing import MeshPairing
from hey_my_buddy.blackboard.store.store import BoardStore
from hey_my_buddy.blackboard.tasks import macro_task_deletion
from hey_my_buddy.blackboard.tasks.inquiry import NodeInquiryChannel
from buddy.node.fixture_daemon import configure_peer
from hey_my_buddy.errors import BoardError
from hey_my_buddy.private_dirs import ensure_private_dir
from hey_my_buddy.private_files import publish_bytes
from hey_my_buddy.protocol.c4_relay import (C4RelaySupervisor, node_credential_path,
                                            read_private_json, write_private_json)
from hey_my_buddy.protocol.mesh_link import decode_link
from hey_my_buddy.protocol.node_client import (
    NodeClient, NodeEndpoint, NodeTarget, attempt_binding, attempt_directory, dispatch_input_path, pull_board_input,
)
from hey_my_buddy.protocol.node_control import dispatch_request_digest
from hey_my_buddy.protocol.live import InquiryPayload, LiveRequest
from hey_my_buddy.protocol.transport import call_service
from protocol.test_c4_relay import bridge, test_binary, until
from support import BoardTestCase
from fake_executable import make_fake_executable


class NodeNetworkPairingTests(BoardTestCase):
    def call(self, operation, **params):
        return call_service(operation, params, state_dir=self.directory)

    def test_unconfigured_board_needs_no_c4(self):
        # Only the interpreter is needed to start the local node.
        with self.daemon(env={"PATH": str(self.workdir("empty-path"))}):
            result = self.call("node-list")
            self.assertEqual(len(result["nodes"]), 1)
            self.assertTrue(result["nodes"][0]["isLocal"])
            self.assertEqual(result["bridges"], [])
            self.assertFalse((self.directory / "network/bridges.json").exists())

    def test_unified_stop_preserves_an_inbound_dispatch_until_its_board_cancels(self):
        binary = test_binary(self)
        with bridge(self.directory, binary) as mesh, self.daemon() as process:
            network = self.call("mesh-configure", action="add", network=mesh)
            health = self.call("health")
            info = health["localNode"]
            self.assertEqual(health["pid"], info["pid"])
            root = self.directory / "local-node"
            for path in (root / "board-ipc", root / "node-owner.lock", self.directory / "board-input.json"):
                self.assertFalse(path.exists(), path)
            inbound_board = str(uuid.uuid4())
            config_path = root / "node-config.json"
            config = read_private_json(config_path)
            token = "b" * 64
            config["boards"].update({inbound_board: {"token": token, "peerNodeId": str(uuid.uuid4()),
                "peerNodeName": "fixture", "pairedAt": "now", "state": "active", "bridgeId": network["bridgeId"]},
                network["boardId"]: "a" * 64})
            from hey_my_buddy.protocol.c4_relay import write_private_json
            write_private_json(config_path, config)

            def client(board, auth):
                def endpoint():
                    relay = read_private_json(self.directory / "network" / "bridges" / network["bridgeId"] / "relay.json")
                    return NodeEndpoint(info["nodeId"], relay["url"], relay["ipcRoot"],
                                        f"hmb-node-{info['nodeId']}")
                result = NodeClient(board, {info["nodeId"]: NodeTarget(auth, endpoint)})
                self.addCleanup(result.close)
                return result

            spoof = client(network["boardId"], "a" * 64)
            with self.assertRaises(AdmissionDenied) as denied:
                spoof.call("node_info", {"boardId": network["boardId"], "nodeId": info["nodeId"]})
            self.assertEqual(denied.exception.code, 724)

            inbound = client(inbound_board, token)
            binding = {"boardId": inbound_board, "nodeId": info["nodeId"], "taskId": str(uuid.uuid4()),
                       "attemptId": str(uuid.uuid4()), "generation": 1}
            launch = binding | {"executionInput": {"sha256": "b" * 64, "sizeBytes": 12}, "allocationId": "ws-" + "1" * 32}
            self.assertEqual(inbound.dispatch_attempt(launch | {
                "ledgerId": info["ledgerId"], "requestSha256": dispatch_request_digest(launch),
            })["status"], "accepted")
            try:
                stop = self.call("stop", drainSeconds=0)
                self.assertFalse(stop["stopped"])
                self.assertEqual(stop["unresolvedAttempts"], [])
                self.assertEqual([row["attemptId"] for row in stop["unresolvedInboundAttempts"]],
                                 [binding["attemptId"]])
                self.assertIsNone(process.poll())
                self.assertEqual(self.call("health")["pid"], health["pid"])
                self.assertTrue(self.call("console", action="status")["running"])
                self.assertFalse(inbound.query_attempt(binding)["cancelRequested"])
                new_work = launch | {"attemptId": str(uuid.uuid4())}
                self.assertEqual(inbound.dispatch_attempt(new_work | {
                    "ledgerId": info["ledgerId"], "requestSha256": dispatch_request_digest(new_work),
                })["status"], "busy")
            finally:
                inbound.call("cancel_attempt", binding | {"ledgerId": info["ledgerId"], "force": True})
                until(lambda: inbound.query_attempt(binding)["stopped"])
            self.assertTrue(self.call("stop", drainSeconds=1)["stopped"])
            self.assertEqual(process.wait(timeout=15), 0)

    def test_node_operations_without_a_daemon_report_offline_status(self):
        board = self.board()
        status = board.call("node_list", {})
        self.assertEqual(status["bridges"], [])
        node_id = str(uuid.uuid4())
        pairing = {"nodeId": node_id, "nodeName": "Remote", "relayRoute": f"hmb-node-{node_id}",
                   "nodeToken": "a" * 64, "boardId": status["boardId"]}
        for operation, request in (("mesh_configure", {}), ("node_pair", pairing)):
            with self.subTest(operation=operation), self.assertRaises(BoardError) as failure:
                board.call(operation, request)
            self.assertEqual(failure.exception.code, "C4_UNAVAILABLE")

    def test_node_changes_publish_committed_events_without_credentials(self):
        store = self.board().store
        node_id = str(uuid.uuid4())
        route = f"hmb-node-{node_id}"
        pairing = {"nodeId": node_id, "nodeName": "Remote", "relayRoute": route, "token": "a" * 64, "bridgeId": str(uuid.uuid4())}
        info = {"nodeName": "Remote", "platform": "test", "arch": "test", "ledgerId": str(uuid.uuid4())}
        seen = []
        cursor = store.events_read({})["head"]

        def observe(_):
            nonlocal cursor
            batch = store.events_read({"after": cursor})
            seen.extend((event["kind"], event["payload"]) for event in batch["events"])
            cursor = batch["cursor"]

        store.on_publish = observe
        store.pair_node(pairing, info)
        store.rename_node(node_id, "Laptop")
        store.revoke_node(node_id)

        node = {"nodeId": node_id, "relayRoute": route}
        self.assertEqual(seen, [
            ("node.paired", node | {"nodeAlias": "Remote", "trustState": "active"}),
            ("node.renamed", node | {"nodeAlias": "Laptop", "trustState": "active"}),
            ("node.revoked", {"nodeId": node_id, "nodeAlias": "Remote", "trustState": "revoked",
                              "relayRoute": None}),
        ])
        with store.db.read() as db:
            self.assertIsNone(db.execute(
                "SELECT 1 FROM execution_nodes WHERE node_id=?", (node_id,)).fetchone())

    def test_pair_rotate_revoke_and_stop_over_c4(self):
        binary = test_binary(self)
        native = Path(__file__).parent / "fixtures" / "node_catalog_codex.py"
        executable = str(make_fake_executable(self.directory / "node-fixture-bin", "codex", source=native))
        with bridge(self.directory, binary) as mesh, self.daemon(
                env={"HMB_CODEX_CLI": executable},
                fixture="blackboard/service/fixtures/daemon_for_network_pairing.py"):
            network = self.call("mesh-configure", action="add", network=mesh)
            board_id = network["boardId"]
            remote_state = self.directory / "remote"
            init = configure_peer({"stateDir": str(remote_state), "nodeName": "remote", "boardId": board_id,
                              "network": mesh | {"relayId": "remote", "seeds": [network["bridges"][0]["seedUrl"]]}})
            node_id = init["nodeId"]
            node_publication = remote_state / "network" / "relay.json"
            board_publication = self.directory / "network" / "bridges" / network["bridgeId"] / "relay.json"
            def start_remote():
                fixture = Path(__file__).parent / "fixtures" / "node_with_live_boundary.py"
                with (self.directory / "remote.log").open("ab") as log:
                    return subprocess.Popen([sys.executable, str(fixture), str(remote_state)], stdin=subprocess.DEVNULL,
                                            stdout=log, stderr=subprocess.STDOUT,
                                            env=self.child_environment({"HMB_CODEX_CLI": executable,
                                                                        "PATH": str(Path(executable).parent) + os.pathsep
                                                                                + os.environ["PATH"]}))

            child = start_remote()
            def node_endpoint():
                if child.poll() is not None:
                    self.fail(f"Standalone node exited with {child.returncode}")
                return read_private_json(node_publication)

            def input_endpoint():
                relay = node_endpoint()
                return {"address": relay["url"], "ipcRoot": relay["ipcRoot"], "name": f"hmb-board-input-{board_id}"}

            def node_client(token):
                def endpoint():
                    relay = read_private_json(board_publication)
                    return NodeEndpoint(node_id, relay["url"], relay["ipcRoot"], init["relayRoute"])
                client = NodeClient(board_id, {node_id: NodeTarget(token, endpoint)})
                self.addCleanup(client.close)
                return client

            store = BoardStore(self.directory)
            try:
                until(node_endpoint)
                paired = until(lambda: self.call("node-pair", **init))
                self.assertEqual(paired["trustState"], "active")
                self.assertEqual((paired["nodeName"], paired["userAlias"], paired["alias"]),
                                 ("remote", None, "remote"))
                with self.assertRaises(BoardError) as mismatched:
                    self.call("node-pair", **(init | {"nodeName": "wrong node"}))
                self.assertEqual(mismatched.exception.code, "INVALID_ARGUMENT")
                self.assertNotIn("token", paired)
                renamed = self.call("node-rename", nodeId=node_id, nodeAlias="laptop")
                self.assertEqual((renamed["nodeName"], renamed["userAlias"], renamed["alias"]),
                                 ("remote", "laptop", "laptop"))
                repaired = self.call("node-pair", **init)
                self.assertEqual((repaired["userAlias"], repaired["alias"]), ("laptop", "laptop"))
                cleared = self.call("node-rename", nodeId=node_id, nodeAlias=None)
                self.assertEqual((cleared["nodeName"], cleared["userAlias"], cleared["alias"]),
                                 ("remote", None, "remote"))
                local_id = next(row["nodeId"] for row in self.call("node-list")["nodes"] if row["isLocal"])
                with self.assertRaises(BoardError) as conflict:
                    self.call("node-rename", nodeId=local_id, nodeAlias="REMOTE")
                self.assertEqual(conflict.exception.code, "ALIAS_CONFLICT")
                renamed = self.call("node-rename", nodeId=node_id, nodeAlias="laptop")

                def discovered_peer():
                    reply = self.call("node-list")
                    return reply if reply["bridges"][0]["peers"] else None

                listing = until(discovered_peer)
                self.assertIn(renamed, listing["nodes"])
                self.assertEqual(listing["bridges"][0]["state"], "online")
                credential = node_credential_path(self.directory, node_id)
                private = [credential, self.directory / "network/bridges.json", remote_state / "node-config.json",
                           board_publication, node_publication]
                if os.name != "nt":
                    for path in private:
                        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
                self.assertEqual(read_private_json(credential)["token"], init["token"])
                for secret in (init["token"], mesh["bridgeToken"], mesh["clusterSecret"]):
                    self.assertNotIn(secret, json.dumps(listing))
                    for database in self.directory.glob("board.sqlite3*"):
                        self.assertNotIn(secret.encode(), database.read_bytes())

                local = next(row for row in listing["nodes"] if row["isLocal"])
                self.assertEqual(self.call("harness-set", harness="codex", nodeId=local["nodeId"],
                                           path=executable)["harness"]["executable"], executable)
                with self.assertRaises(BoardError) as denied:
                    self.call("harness-set", harness="codex", nodeId=node_id, path=executable)
                self.assertEqual(denied.exception.code, "REMOTE_HARNESS_PATH_FORBIDDEN")

                node = node_client(init["token"])
                refresh_request = {"boardId": board_id, "nodeId": node_id, "harnesses": ["codex"]}
                with self.assertRaises(BoardError) as invalid_discovery:
                    node.refresh_harnesses(refresh_request | {"manualPath": executable})
                self.assertEqual(invalid_discovery.exception.code, "NODE_CATALOG_STREAM")
                snapshot = node.refresh_harnesses(refresh_request)
                discovery = next(entry for entry in snapshot["harnesses"] if entry["harness"] == "codex")
                self.assertEqual(discovery["status"], "ready")
                self.assertTrue(discovery["candidates"])
                self.assertNotIn(executable, json.dumps(discovery))
                self.assertNotIn("command", discovery)
                self.assertTrue(all("path" not in row for row in discovery["candidates"]))
                self.assertEqual(snapshot, node.get_catalog_snapshot({"boardId": board_id, "nodeId": node_id}))

                reply = self.call("capabilities", nodeId=node_id, harness="codex", refresh=True)
                health = next(row for row in reply["harnesses"] if row["harness"] == "codex")
                self.assertEqual((health["nodeId"], health["status"]), (node_id, "ready"), health)
                self.assertNotIn(executable, json.dumps(health))
                with store.db.read() as db:
                    catalog_before = [tuple(row) for row in db.execute(
                        "SELECT node_id,concurrency_group_id,pending_since,confirmed_absent_at FROM model_services"
                        " WHERE harness='codex' AND model='fixture-model' ORDER BY node_id")]
                    buddies_before = [tuple(row) for row in db.execute(
                        "SELECT * FROM buddies WHERE node_id=? ORDER BY buddy_id", (node_id,))]
                self.assertEqual({row[0] for row in catalog_before}, {local["nodeId"], node_id})
                self.assertEqual(len({row[1] for row in catalog_before}), 1)
                self.assertTrue(buddies_before)
                fact, content = self.frozen_input(store, board_id, node_id)
                try:
                    self.exercise_pairing(store, init, fact, content, input_endpoint, node_client,
                                          credential, board_publication)
                finally:
                    # The test input cannot launch an execution. Release the synthetic Board claim after the assertion.
                    store.release_execution(fact["attemptId"], reason="fixture-input-cannot-launch")
                target = self.settled_macro_with_session(store, node_id)
                store.local_node = SimpleNamespace(board_id=board_id, node_id=local["nodeId"])
                store.node_pool = NodePool(store, store.local_node, bridges=SimpleNamespace(
                    config=lambda _: {}, endpoint=lambda _: read_private_json(board_publication)))
                (remote_state / "close-fixture").touch()
                self.assertEqual(child.wait(timeout=15), 0)
                self.assertFalse(node_publication.exists())
                def remote_probe_unknown():
                    reply = self.call("capabilities", nodeId=node_id, harness="codex", refresh=True)
                    probe = next(record for record in reply["harnesses"] if record["harness"] == "codex")
                    return probe if probe["lastProbe"]["status"] == "unknown" else None

                self.assertEqual(until(remote_probe_unknown)["status"], "ready")
                with store.db.read() as db:
                    self.assertEqual(catalog_before, [tuple(row) for row in db.execute(
                        "SELECT node_id,concurrency_group_id,pending_since,confirmed_absent_at FROM model_services"
                        " WHERE harness='codex' AND model='fixture-model' ORDER BY node_id")])
                    self.assertEqual(buddies_before, [tuple(row) for row in db.execute(
                        "SELECT * FROM buddies WHERE node_id=? ORDER BY buddy_id", (node_id,))])
                pending = macro_task_deletion.delete(store, target, 1)
                self.assertEqual(pending["state"], "deleting")
                self.assertEqual(pending["failures"][0]["objectKind"], "native-session")
                with store.db.read() as db:
                    self.assertIsNotNone(db.execute("SELECT 1 FROM attempts WHERE attempt_id='remote-session-fixture'").fetchone())
                child = start_remote()
                until(node_endpoint)

                last = pending

                def retry_deletion():
                    nonlocal last
                    last = macro_task_deletion.delete(store, target, 1)
                    return last if last["state"] == "deleted" else None

                try:
                    done = until(retry_deletion, timeout=60)
                except AssertionError as error:
                    raise AssertionError(last) from error
                self.assertEqual(done["deletionId"], pending["deletionId"])
                (remote_state / "close-fixture").touch()
                self.assertEqual(child.wait(timeout=15), 0)
                self.call("node-revoke", nodeId=node_id)
                disabled = self.call("mesh-configure", action="remove", bridgeId=network["bridgeId"])
                self.assertEqual(disabled["bridges"], [])
                self.assertFalse(board_publication.exists())
            finally:
                if store.node_pool is not None:
                    store.node_pool.close()
                store.db.close()
                if child.poll() is None:
                    (remote_state / "close-fixture").touch()
                    child.wait(timeout=15)

    def settled_macro_with_session(self, store, node_id):
        cwd = str(self.workdir("remote-session-project"))
        target = self.call("create", cwd=cwd, title="Remote session", goal="Delete the session")["macroTaskId"]
        run = self.call("submit", cwd=cwd, title="Remote session", task="fixture", macroTaskId=target,
                        checkout="none", access="read", buddy="route", expectedSeconds=30)["runId"]
        self.call("cancel", runId=run, note="Synthetic closed workflow with a remote session")
        attempt_id = "remote-session-fixture"
        session_id = "owned-session"
        receipt = {"result": {"nativeSession": {"harness": "codex", "sessionId": session_id, "captured": True,
                                                "storageOwner": "harness-user-store", "resumeMode": "initial"},
                              "nativeCheckpoint": {"version": 1, "sessionId": session_id,
                                                   "taskId": run, "attemptId": attempt_id}}}
        with store.db.write() as db:
            now = store.now()
            db.execute("INSERT INTO attempts(node_id,attempt_id,task_id,generation,nonce_verifier,execution_state,"
                       "adapter,shutdown_confirmed,result_json,result_form,created_at,updated_at)"
                       " VALUES(?,?,?,1,'fixture','finished','codex',1,?,'archived-report-v1',?,?)",
                       (node_id, attempt_id, run, json.dumps(receipt), now, now))
        return target

    def exercise_inquiry_and_cleanup(self, client, binding, remote_state):
        # The real node serves an attempt-bound journal after its live endpoint
        # closes. Supply the same private files a native turn would have written.
        turn_id = str(uuid.uuid4())
        inquiry_id = "inq-fixture"
        question = "What remains?"
        digest = sha256(question.encode()).hexdigest()
        files = ensure_private_dir(attempt_directory(remote_state, binding) / "files")
        evidence = ensure_private_dir(remote_state / "inquiry-fixture")
        journal = ensure_private_dir(evidence / "attempts" / binding["taskId"] / binding["attemptId"])
        publish_bytes(files / "execution-input.json",
                      json.dumps({"stateDir": str(evidence), "claim": {"turn": {"turnId": turn_id}}}).encode())
        channel = NodeInquiryChannel(SimpleNamespace(client=client), binding, turn_id)
        request = LiveRequest(identity=channel.identity, request_id=inquiry_id, kind="inquiry",
                              payload=InquiryPayload(question_id=inquiry_id, question=question))
        # Gate the synthetic execution boundary only. Both requests pass through
        # the real NodeControl resource over C4, including binding and admission.
        fixture = remote_state / "fixture-live"
        args = (binding["boardId"], binding["nodeId"], binding["taskId"], binding["attemptId"], binding["generation"])
        predicate = " WHERE (board_id,node_id,task_id,attempt_id,generation)=(?,?,?,?,?)"
        fixture.touch()
        try:
            with sqlite3.connect(remote_state / "node.sqlite3") as db:
                self.assertEqual(db.execute("UPDATE dispatches SET stopped=0,progress=?" + predicate,
                                            (json.dumps({"liveEndpoint": "fixture"}), *args)).rowcount, 1)
            self.assertEqual(channel.request(request, timeout_ms=1000), {"observed": True, "status": "answered"})
        finally:
            with sqlite3.connect(remote_state / "node.sqlite3") as db:
                db.execute("UPDATE dispatches SET stopped=1,progress='{}'" + predicate, args)
            fixture.unlink()
        with self.assertRaises(BoardError) as closed:
            channel.request(request, timeout_ms=1000)
        self.assertEqual(closed.exception.code, "LIVE_UNAVAILABLE")
        committed = channel.committed(inquiry_id, timeout_ms=1000)
        self.assertEqual(committed["questionSha256"], digest)
        self.assertEqual(committed["answer"]["text"], "Settled")

        with sqlite3.connect(remote_state / "node.sqlite3") as db:
            db.execute("INSERT INTO board_sessions VALUES (?,'codex','owned-session')", (binding["boardId"],))
            db.execute("INSERT INTO board_sessions VALUES (?,'codex','another-boards-session')",
                       (str(uuid.uuid4()),))
        sessions = [{"harness": "codex", "sessionId": identifier}
                    for identifier in ("owned-session", "another-boards-session")]
        response = client.call("delete_sessions", {"boardId": binding["boardId"], "nodeId": binding["nodeId"],
                                                   "sessions": sessions}, timeout=30)
        self.assertEqual(response["deleted"], sessions[:1])

    def frozen_input(self, store, board_id, node_id):
        task = store.task_submit({"requestId": "input-fixture", "task": "fixture", "adapter": "command",
                                  "cwd": str(self.workdir()), "argv": [sys.executable, "-c", "pass"],
                                  "expectedSeconds": 30})["task"]["runId"]
        claim = store.admit_execution(task_id=task)["claim"]["attempt"]
        binding = {"boardId": board_id, "nodeId": node_id, "taskId": task, "attemptId": claim["attemptId"],
                   "generation": claim["generation"]}
        content = b"private frozen input for one attempt"
        reference = {"sizeBytes": len(content), "sha256": sha256(content).hexdigest()}
        path = dispatch_input_path(self.directory / "dispatch-inputs", binding, portable=True)
        ensure_private_dir(path.parent)
        publish_bytes(path, content)
        with store.db.write() as db:
            db.execute("UPDATE attempts SET node_id=? WHERE attempt_id=?", (node_id, binding["attemptId"]))
            db.execute("UPDATE attempt_dispatches SET input_ref_json=?, dispatch_state='accepted' "
                       "WHERE attempt_id=?", (json.dumps({"executionInput": reference}), binding["attemptId"]))
        return binding | reference, content

    def exercise_pairing(self, store, init, fact, content, input_endpoint, node_client,
                         credential, board_publication):
        node_id, board_id = init["nodeId"], init["boardId"]
        token = init["token"]
        destination = self.directory / "pulled"
        binding = {"nodeId": node_id, "boardId": board_id}

        def pull(auth=token, binding=fact):
            return pull_board_input(input_endpoint(), auth, binding, destination)

        def denied(action):
            with self.assertRaises(AdmissionDenied) as error:
                action()
            self.assertEqual(error.exception.code, 724)
            self.assertEqual(error.exception.transport_phase, "pre_dispatch")

        self.assertEqual(until(pull).read_bytes(), content)
        denied(lambda: pull("b" * 64))
        denied(lambda: pull(binding=fact | {"attemptId": str(uuid.uuid4())}))

        publication = read_private_json(board_publication)
        old_board_relay = publication["pid"]
        process = psutil.Process(old_board_relay)
        self.assertIn(str(board_publication.parent / "relay-state"), process.cmdline())
        process.kill()
        until(lambda: read_private_json(board_publication)["pid"] != old_board_relay)
        until(pull, timeout=75)

        old = node_client(token)
        self.assertEqual(old.call("node_info", binding)["nodeId"], node_id)
        self.assertTrue(read_private_json(self.directory / "remote" / "sink.json")["address"].startswith("ipc://"))
        # The deliberately invalid launch input proves fetch_input used the remote route.
        # The node retains the downloaded bytes and proves it started no process.
        key = attempt_binding(fact)
        launch = key | {"executionInput": {field: fact[field] for field in ("sha256", "sizeBytes")},
                        "allocationId": "ws-" + "1" * 32}
        dispatch = launch | {"requestSha256": dispatch_request_digest(launch), "ledgerId": init["ledgerId"]}
        self.assertEqual(old.dispatch_attempt(dispatch)["status"], "accepted")

        def stopped():
            observation = old.query_attempt(key)
            return observation if observation["stopped"] else None

        self.assertEqual(until(stopped)["stopReason"], "launch-material-invalid")
        download = attempt_directory(self.directory / "remote", key) / "input.download"
        self.assertEqual(download.read_bytes(), content)
        self.exercise_inquiry_and_cleanup(old, key, self.directory / "remote")
        rotated = configure_peer({"stateDir": str(self.directory / "remote"), "nodeName": "remote",
                                  "boardId": board_id})["token"]
        denied(lambda: old.call("node_info", binding))
        denied(lambda: pull(rotated))
        self.call("node-pair", **(init | {"token": rotated, "nodeAlias": "laptop"}))
        self.assertEqual(node_client(rotated).call("node_info", binding)["nodeId"], node_id)
        pull(rotated)
        denied(pull)

        before = store.dispatch_snapshots(node_id)[0]
        with store.db.read() as db:
            claims = db.execute("SELECT count(*) FROM resource_claims WHERE attempt_id=?", (fact["attemptId"],)).fetchone()[0]
        self.assertEqual(self.call("node-revoke", nodeId=node_id)["trustState"], "revoked")
        self.assertFalse(credential.exists())
        denied(lambda: pull(rotated))
        with self.assertRaises(BoardError) as freed:
            self.call("submit", title="freed alias", task="fixture", macroTaskId="standalone",
                      cwd=str(self.workdir()), checkout="none", access="read", buddy="route",
                      expectedSeconds=30, executionTarget="laptop")
        self.assertEqual(freed.exception.code, "INVALID_ARGUMENT")
        with self.assertRaises(BoardError) as revoked:
            self.call("submit", title="revoked node", task="fixture", macroTaskId="standalone",
                      cwd=str(self.workdir()), checkout="none", access="read", buddy="route",
                      expectedSeconds=30, executionTarget=node_id)
        self.assertEqual(revoked.exception.code, "NODE_REVOKED")
        with store.db.read() as db:
            self.assertEqual(store._admission_blocker(db, {"adapter": "command", "cwd": str(self.workdir())},
                                                      node_id=node_id), "node-revoked")
            self.assertEqual(db.execute("SELECT count(*) FROM resource_claims WHERE attempt_id=?",
                                        (fact["attemptId"],)).fetchone()[0], claims)
        node = SimpleNamespace(board_id=board_id, node_id=node_id, client=Mock())
        scheduler = ExecutionScheduler(SimpleNamespace(store=store), node, live_registry=None)
        with self.assertRaises(BoardError) as dispatch:
            scheduler._dispatch(before, binding)
        self.assertEqual(dispatch.exception.code, "NODE_REVOKED")
        node.client.dispatch_attempt.assert_not_called()
        after = store.dispatch_snapshots(node_id)[0]
        self.assertEqual(after, before)
        self.assertEqual(after["shutdown_confirmed"], 0)
        self.call("node-pair", **(init | {"token": rotated, "nodeAlias": "laptop"}))


if __name__ == "__main__":
    import unittest
    unittest.main()


class ThreeNodeMeshPairingTests(BoardTestCase):
    def test_ticket_pairing_replay_and_same_mesh_reuse_without_relay_restart(self):
        binary = test_binary(self)
        ids = [str(uuid.uuid4()) for _ in range(3)]
        boards = [str(uuid.uuid4()) for _ in range(3)]
        ledgers = [str(uuid.uuid4()) for _ in range(3)]
        roots = [self.directory / f"mesh-node-{index}" for index in range(3)]
        grants = [{} for _ in range(3)]
        commits = [{} for _ in range(3)]
        relays = []
        bridge_ids = [str(uuid.uuid4()) for _ in range(3)]
        configs = [None, None, None]
        infos = [{"nodeId": ids[i], "nodeBoardId": boards[i], "nodeName": f"node-{i}",
                  "ledgerId": ledgers[i], "platform": sys.platform, "arch": "test"} for i in range(3)]
        index_by_id = {node_id: index for index, node_id in enumerate(ids)}

        def make_pairing(index):
            def grant(record):
                previous = grants[index].get(record["boardId"])
                if previous is not None and previous != record:
                    raise BoardError("NODE_INBOUND_CONFLICT", "Inbound grant changed")
                grants[index][record["boardId"]] = record.copy()
                return record

            def verify(node_id, token, expected_board_id, bridge_id):
                self.assertEqual(bridge_id, bridge_ids[index])
                peer = index_by_id[node_id]
                if (boards[peer] != expected_board_id or
                        grants[peer].get(boards[index], {}).get("token") != token):
                    raise BoardError("NODE_AUTH_FAILED", "NodeControl.node_info rejected pairing token")
                return infos[peer].copy()

            def commit(params, info):
                previous = commits[index].get(params["nodeId"])
                if previous is not None and previous["token"] != params["token"]:
                    raise BoardError("PAIRING_CONFLICT", "Credential rotated on retry")
                commits[index][params["nodeId"]] = params.copy()
                return params

            class Bridges:
                def pin(self, _bridge_id):
                    return nullcontext()

                def select(self, bridge_id=None):
                    return bridge_id or bridge_ids[index]

                def config(self, _bridge_id):
                    return configs[index]

                def configs(self):
                    return [configs[index]]

                def endpoint(self, _bridge_id):
                    return relays[index].endpoint()

                def status(self):
                    status = relays[index].status()
                    return [status | {'bridgeId': bridge_ids[index],
                                      'state': 'online' if status['running'] else 'offline'}]

                def merge_seeds(self, _bridge_id, seeds):
                    configs[index]['seeds'] = list(dict.fromkeys([*configs[index].get('seeds', []), *seeds]))

                def add(self, _network):
                    raise AssertionError('A same-mesh ticket must reuse the running relay')

            return MeshPairing(roots[index], node_id=ids[index], board_id=boards[index],
                               node_name=lambda: infos[index]["nodeName"],
                               bridges=Bridges(), conflict=lambda *_: None,
                               grant_inbound=grant, revoke_inbound=lambda board: grants[index].pop(board, None),
                               list_inbound=lambda: list(grants[index].values()), verify_node=verify, commit_outbound=commit,
                               upgrading=lambda: False, local_info=lambda: infos[index].copy())

        meshes = [make_pairing(index) for index in range(3)]
        with bridge(self.directory, binary) as network:
            try:
                seed = None
                for index in range(3):
                    config = network | {"relayId": f"hmb-node-{ids[index]}", 'bridgeId': bridge_ids[index]}
                    if seed is not None:
                        config["seeds"] = [seed]
                    configs[index] = config
                    relay = C4RelaySupervisor(roots[index] / "network", config,
                                              lambda url, root, i=index: meshes[i].register_relay(bridge_ids[i], url, root),
                                              routes=(f"hmb-pair-{ids[index]}",))
                    relay.start()
                    relays.append(relay)
                    if seed is None:
                        seed = relay.endpoint()["seedUrl"]

                def reachable(index):
                    try:
                        return meshes[index]._rpc(bridge_ids[index], f"hmb-pair-{ids[1]}", "preview", {})
                    except Exception:
                        return None

                for index in (0, 2):
                    until(lambda: reachable(index), timeout=30)
                relay_pid = read_private_json(roots[0] / "network" / "relay.json")["pid"]
                ticket = meshes[1].invite()["link"]
                ticket_fact = decode_link(ticket, "hmb-pair")
                self.assertEqual(ticket_fact["mesh"]["bridge"], network["bridge"])
                self.assertEqual(ticket_fact["mesh"]["clusterSecret"], network["clusterSecret"])
                joined = meshes[0].pair(ticket)
                self.assertEqual(joined["status"], "complete")
                self.assertEqual(commits[1][ids[0]]["token"], grants[0][boards[1]]["token"])
                self.assertEqual(read_private_json(roots[0] / "network" / "relay.json")["pid"], relay_pid)

                sent = meshes[0]._state["claims"][ticket_fact["inviteId"]]
                replay = {"inviteId": ticket_fact["inviteId"], "inviteSecret": ticket_fact["inviteSecret"],
                          "initiatorNodeId": ids[0], "initiatorBoardId": boards[0],
                          "initiatorNodeName": sent["initiatorNodeName"],
                          "initiatorPlatform": sent["initiatorPlatform"], "initiatorArch": sent["initiatorArch"],
                          "direction": "one-way", "reverseToken": sent["initiatorToken"],
                          "reverseRelayRoute": f"hmb-node-{ids[0]}", "reverseInputRoute": f"hmb-board-input-{boards[0]}",
                          "contractVersion": sent["peer"]["contractVersion"]}
                original = meshes[0]._rpc(bridge_ids[0], ticket_fact["pairRoute"], "claim_invite", replay)
                self.assertNotIn("token", original)
                with meshes[1]._lock:
                    meshes[1]._state["invites"][ticket_fact["inviteId"]]["expiresAt"] = int(time.time()) - 1
                    meshes[1]._save()
                self.assertEqual(meshes[0]._rpc(bridge_ids[0], ticket_fact["pairRoute"], "claim_invite", replay), original)
                with self.assertRaises(BoardError) as rival:
                    meshes[2]._rpc(bridge_ids[2], ticket_fact["pairRoute"], "claim_invite", replay | {
                        "initiatorNodeId": ids[2], "initiatorBoardId": boards[2],
                        "reverseRelayRoute": f"hmb-node-{ids[2]}", "reverseInputRoute": f"hmb-board-input-{boards[2]}",
                        "initiatorNodeName": infos[2]["nodeName"]})
                self.assertEqual(rival.exception.code, "PAIRING_INVITE_CLAIMED")
                with meshes[1]._lock:
                    meshes[1]._state["invites"][ticket_fact["inviteId"]]["claimAt"] -= 61
                    meshes[1]._save()
                with self.assertRaises(BoardError) as too_late:
                    meshes[0]._rpc(bridge_ids[0], ticket_fact["pairRoute"], "claim_invite", replay)
                self.assertEqual(too_late.exception.code, "PAIRING_INVITE_EXPIRED")

                reciprocal_ticket = meshes[1].invite(direction="bidirectional")["link"]
                reciprocal = meshes[2].pair(reciprocal_ticket)
                self.assertEqual(reciprocal["status"], "complete")
                self.assertEqual(commits[2][ids[1]]["token"],
                                 grants[1][boards[2]]["token"])
                self.assertEqual(commits[1][ids[2]]["token"],
                                 grants[2][boards[1]]["token"])
                try:
                    meshes[2]._rpc(bridge_ids[2], f"hmb-pair-{ids[0]}", "preview", {})
                except BoardError as error:
                    self.fail(f"Pairing route became unreachable: {error}")
            finally:
                for relay in reversed(relays):
                    relay.stop()
