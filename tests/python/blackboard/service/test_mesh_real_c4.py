"""Three unified private Boards join and pair through one real c4 bridge."""

from contextlib import contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import time
import uuid

from c_two.error import AdmissionDenied

from hey_my_buddy.blackboard.store.store import BoardStore
from hey_my_buddy.errors import BoardError
from hey_my_buddy.private_dirs import ensure_private_dir
from hey_my_buddy.private_files import publish_bytes
from hey_my_buddy.protocol.c4_relay import node_credential_path, read_private_json
from hey_my_buddy.protocol.mesh_link import decode_link
from hey_my_buddy.protocol.node_client import NodeClient, NodeEndpoint, NodeTarget, dispatch_input_path, pull_board_input
from hey_my_buddy.protocol.transport import _read_endpoint
from protocol.test_c4_relay import bridge, test_binary, until
from support import (
    DAEMON_READY_TIMEOUT_SECONDS, BoardTestCase, _child_environment, assert_private_processes_gone,
)


class RealC4MeshTests(BoardTestCase):
    @contextmanager
    def private_daemon(self, root: Path):
        """Run the actual unified service with its own Board, home and runtime."""
        root.mkdir(mode=0o700, exist_ok=True)
        log_path = root / "daemon.log"
        with log_path.open("ab") as log:
            child = subprocess.Popen(
                [sys.executable, "-m", "hey_my_buddy.cli.daemon"],
                env=_child_environment(root), stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                start_new_session=True,
            )
            self.children = getattr(self, "children", [])
            self.children.append(child)
            try:
                deadline = time.monotonic() + DAEMON_READY_TIMEOUT_SECONDS
                while time.monotonic() < deadline:
                    endpoint = _read_endpoint(root)
                    if endpoint is not None:
                        try:
                            self.call(root, "health")
                        except BoardError:
                            pass
                        else:
                            break
                    if child.poll() is not None:
                        self.fail(f"Private daemon exited: {log_path.read_text(encoding='utf-8')[-2000:]}")
                    time.sleep(0.05)
                else:
                    self.fail(f"Private daemon did not become healthy: {log_path.read_text(encoding='utf-8')[-2000:]}")
                yield child
            finally:
                try:
                    if child.poll() is None:
                        response = self.call(root, "stop", drainSeconds=5)
                        self.assertTrue(response["stopped"], response)
                    child.wait(timeout=15)
                    assert_private_processes_gone(root)
                finally:
                    if child.poll() is None:
                        child.terminate()
                        child.wait(timeout=15)

    @staticmethod
    def call(root: Path, operation: str, **params):
        """A fresh private CLI process owns each Board's frozen local RPC domain."""
        result = subprocess.run(
            [sys.executable, "-m", "hey_my_buddy.cli.main", operation, "--params-file", "-"],
            input=json.dumps(params), capture_output=True, text=True, encoding="utf-8",
            env=_child_environment(root), timeout=60,
        )
        try:
            payload = json.loads(result.stdout)
        except ValueError as error:
            raise AssertionError(f"Private {operation} CLI failed: {result.stderr[-1000:]}") from error
        if result.returncode:
            failure = payload.get("error", {})
            raise BoardError(failure.get("code", "CLI_FAILED"), failure.get("message", str(payload)))
        return payload

    @staticmethod
    def peer_client(source: Path, source_board: str, target_node: str) -> NodeClient:
        credential = read_private_json(node_credential_path(source, target_node))

        def endpoint():
            relay = read_private_json(source / "network" / "relay.json")
            return NodeEndpoint(target_node, relay["url"], relay["ipcRoot"], f"hmb-node-{target_node}")

        return NodeClient(source_board, {target_node: NodeTarget(credential["token"], endpoint)})

    def assert_peer_info(self, source: Path, source_board: str, target_node: str, target_board: str):
        client = self.peer_client(source, source_board, target_node)
        try:
            info = client.call("node_info", {"boardId": source_board, "nodeId": target_node})
        finally:
            client.close()
        self.assertEqual(info["nodeId"], target_node)
        self.assertEqual(info["nodeBoardId"], target_board)
        return info

    def assert_persisted_peer(self, source: Path, source_board: str, target_node: str, target_board: str):
        credential_path = node_credential_path(source, target_node)
        credential = read_private_json(credential_path)
        self.assertEqual(credential["nodeId"], target_node)
        self.assertRegex(credential["token"], r"^[0-9a-f]{64}$")
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(credential_path.stat().st_mode), 0o600)
        peer = next(node for node in self.call(source, "node-list")["nodes"] if node["nodeId"] == target_node)
        self.assertEqual((peer["peerBoardId"], peer["trustState"]), (target_board, "active"))
        self.assert_peer_info(source, source_board, target_node, target_board)
        return credential["token"]

    def assert_inbound(self, root: Path, source_board: str, source_node: str, token: str):
        config = read_private_json(root / "local-node" / "node-config.json")
        grant = config["boards"][source_board]
        self.assertEqual((grant["peerNodeId"], grant["token"], grant["state"]),
                         (source_node, token, "active"))

    def pull_real_board_input(self, source: Path, target: Path, source_board: str, target_node: str, token: str):
        """Authorize one frozen dispatch on the live source Board and fetch it over c4."""
        store = BoardStore(source)
        try:
            work = source / "work"
            work.mkdir(exist_ok=True)
            task_id = store.task_submit({"requestId": str(uuid.uuid4()), "task": "input transfer fixture",
                                         "adapter": "command", "cwd": str(work),
                                         "argv": [sys.executable, "-c", "pass"],
                                         "expectedSeconds": 30})["task"]["runId"]
            attempt = store.admit_execution(task_id=task_id)["claim"]["attempt"]
            binding = {"boardId": source_board, "nodeId": target_node, "taskId": task_id,
                       "attemptId": attempt["attemptId"], "generation": attempt["generation"]}
            content = b"frozen input from the live source Board through its c4 BoardInput route"
            fact = binding | {"sha256": sha256(content).hexdigest(), "sizeBytes": len(content)}
            path = dispatch_input_path(source / "dispatch-inputs", binding, portable=True)
            ensure_private_dir(path.parent)
            publish_bytes(path, content)
            with store.db.write() as db:
                db.execute("UPDATE attempts SET node_id=? WHERE attempt_id=?", (target_node, attempt["attemptId"]))
                db.execute("UPDATE attempt_dispatches SET input_ref_json=?, dispatch_state='accepted' WHERE attempt_id=?",
                           (json.dumps({"executionInput": {"sha256": fact["sha256"],
                                                         "sizeBytes": fact["sizeBytes"]}}), attempt["attemptId"]))
            relay = read_private_json(target / "network" / "relay.json")
            endpoint = {"address": relay["url"], "ipcRoot": relay["ipcRoot"],
                        "name": f"hmb-board-input-{source_board}"}
            destination = target / "pulled-input"
            self.assertEqual(until(lambda: pull_board_input(endpoint, token, fact, destination)).read_bytes(), content)
            with self.assertRaises(AdmissionDenied) as denied:
                pull_board_input(endpoint, "0" * 64, fact, target / "denied-input")
            self.assertEqual(denied.exception.code, 724)
        finally:
            if "attempt" in locals():
                store.release_execution(attempt["attemptId"], reason="fixture-input-transfer-complete")
            store.db.close()

    def test_mesh_link_three_unified_daemons_pair_and_fetch_input(self):
        roots = [self.directory / name for name in ("node-a", "node-b", "node-c")]
        a, b, c = roots
        with bridge(self.directory, test_binary(self)) as network, self.private_daemon(a), self.private_daemon(c):
            initial = self.call(a, "mesh-configure", network=network)
            self.assertTrue(initial["running"])
            link = self.call(a, "mesh-link")["link"]
            mesh = decode_link(link, "hmb-mesh")
            self.assertEqual(mesh["seeds"][0], initial["seedUrl"])
            self.assertEqual((mesh["bridge"], mesh["bridgeToken"], mesh["clusterSecret"]),
                             (network["bridge"], network["bridgeToken"], network["clusterSecret"]))
            joined_c = self.call(c, "mesh-join", link=link)
            self.assertTrue(joined_c["running"])
            with self.private_daemon(b):
                joined_b = self.call(b, "mesh-join", link=link)
                self.assertTrue(joined_b["running"])
                boards = [self.call(root, "node-list")["network"]["boardId"] for root in roots]
                nodes = [next(row["nodeId"] for row in self.call(root, "node-list")["nodes"] if row["isLocal"])
                         for root in roots]
                self.assertEqual(len(set(boards)), 3)
                self.assertEqual(len(set(nodes)), 3)

                for index, root in enumerate(roots):
                    expected = {nodes[peer] for peer in range(3) if peer != index}
                    def discover_peers():
                        peers = self.call(root, "mesh-discover")["discoveredPeers"]
                        return peers if {row["nodeId"] for row in peers} == expected else None

                    peers = until(discover_peers, timeout=45)
                    network_status = self.call(root, "node-list")["network"]
                    peer_pair_routes = {route["name"] for route in network_status["routes"]
                                        if route.get("locality") == "peer"
                                        and route.get("name", "").startswith("hmb-pair-")}
                    self.assertEqual(peer_pair_routes, {f"hmb-pair-{node_id}" for node_id in expected})
                    self.assertEqual({row["pairRoute"] for row in peers},
                                     {f"hmb-pair-{node_id}" for node_id in expected})
                    self.assertTrue(all(row["boardId"] in boards for row in peers))

                expanded = decode_link(self.call(a, "mesh-link")["link"], "hmb-mesh")
                self.assertGreaterEqual(set(expanded["seeds"]),
                                        {initial["seedUrl"], joined_b["seedUrl"], joined_c["seedUrl"]})

                pending = self.call(a, "mesh-pair", target=f"hmb-pair-{nodes[1]}", bidirectional=True)
                request_id = pending["requestId"]
                self.assertEqual(pending["status"], "pending")
                self.assertRegex(pending["sas"], r"^[0-9]{6}$")
                incoming = next(row for row in self.call(b, "mesh-requests")["pairingRequests"]
                                if row["requestId"] == request_id)
                self.assertEqual((incoming["sas"], incoming["boardId"], incoming["direction"]),
                                 (pending["sas"], boards[0], "bidirectional"))
                self.assertEqual(self.call(b, "mesh-approve", requestId=request_id)["status"], "approved")
                self.assertEqual(self.call(a, "mesh-complete", requestId=request_id)["status"], "complete")

                token_a_to_b = self.assert_persisted_peer(a, boards[0], nodes[1], boards[1])
                token_b_to_a = self.assert_persisted_peer(b, boards[1], nodes[0], boards[0])
                self.assert_inbound(b, boards[0], nodes[0], token_a_to_b)
                self.assert_inbound(a, boards[1], nodes[1], token_b_to_a)
                self.pull_real_board_input(a, b, boards[0], nodes[1], token_a_to_b)

                one_way = self.call(c, "mesh-pair", target=f"hmb-pair-{nodes[0]}")
                incoming = next(row for row in self.call(a, "mesh-requests")["pairingRequests"]
                                if row["requestId"] == one_way["requestId"])
                self.assertEqual(one_way["sas"], incoming["sas"])
                self.assertEqual(incoming["direction"], "one-way")
                self.call(a, "mesh-approve", requestId=one_way["requestId"])
                self.assertEqual(self.call(c, "mesh-complete", requestId=one_way["requestId"])["status"], "complete")
                token_c_to_a = self.assert_persisted_peer(c, boards[2], nodes[0], boards[0])
                self.assert_inbound(a, boards[2], nodes[2], token_c_to_a)
                self.assertNotIn(nodes[2], {row["nodeId"] for row in self.call(a, "node-list")["nodes"]})
                self.assertFalse(node_credential_path(a, nodes[2]).exists())

                self.assertFalse(self.call(c, "node-network", action="disable")["running"])
                self.assertFalse((c / "network" / "config.json").exists())
                ticket = self.call(b, "mesh-invite", includeMesh=True)["link"]
                invitation = decode_link(ticket, "hmb-pair")
                self.assertEqual(invitation["nodeId"], nodes[1])
                self.assertEqual(invitation["mesh"]["bridge"], network["bridge"])
                self.assertIn(joined_b["seedUrl"], invitation["mesh"]["seeds"])
                # The invitation must reconfigure C's offline relay before claiming B.
                self.assertEqual(self.call(c, "mesh-pair", target=ticket)["status"], "complete")
                self.assertTrue(self.call(c, "node-list")["network"]["running"])
                token_c_to_b = self.assert_persisted_peer(c, boards[2], nodes[1], boards[1])
                self.assert_inbound(b, boards[2], nodes[2], token_c_to_b)

            # The second daemon instance must load the same durable pair and NodeControl grant.
            with self.private_daemon(b):
                self.assert_persisted_peer(b, boards[1], nodes[0], boards[0])
                self.assert_peer_info(a, boards[0], nodes[1], boards[1])
                self.assert_inbound(b, boards[0], nodes[0], token_a_to_b)
                self.assert_inbound(b, boards[2], nodes[2], token_c_to_b)
