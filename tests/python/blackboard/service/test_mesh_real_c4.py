"""Three unified private Boards join and pair through one real c4 bridge."""

from contextlib import closing, contextmanager
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
import os
from pathlib import Path
import stat
import sqlite3
import subprocess
import sys
import time
import uuid

from c_two.error import AdmissionDenied, CCBaseError

from hey_my_buddy.blackboard.store.store import BoardStore
from hey_my_buddy.errors import BoardError
from hey_my_buddy.private_dirs import ensure_private_dir
from hey_my_buddy.private_files import publish_bytes
from hey_my_buddy.protocol.c4_relay import node_credential_path, read_private_json
from hey_my_buddy.protocol.mesh_link import decode_link, encode_link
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
        with closing(sqlite3.connect(source / 'board.sqlite3')) as db:
            bridge_id = db.execute('SELECT bridge_id FROM execution_nodes WHERE node_id=?', (target_node,)).fetchone()[0]

        def endpoint():
            relay = read_private_json(source / "network" / 'bridges' / bridge_id / "relay.json")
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
            config = read_private_json(target / 'local-node/node-config.json')
            bridge_id = config['boards'][source_board]['bridgeId']
            relay = read_private_json(target / "network" / 'bridges' / bridge_id / "relay.json")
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

    def test_ticket_only_pairing_same_mesh_reuse_conflict_and_input_transfer(self):
        roots = [self.directory / name for name in ("node-a", "node-b", "node-c")]
        a, b, c = roots
        with bridge(self.directory, test_binary(self)) as network, self.private_daemon(a), self.private_daemon(c):
            initial = self.call(a, "mesh-configure", action='add', network=network)
            self.assertEqual(initial['bridges'][0]['state'], 'online')
            ticket = self.call(a, "mesh-invite")["link"]
            invitation = decode_link(ticket, "hmb-pair")
            self.assertEqual(invitation["nodeId"], next(
                row["nodeId"] for row in self.call(a, "node-list")["nodes"] if row["isLocal"]))
            self.assertEqual(invitation["mesh"]["bridge"], network["bridge"])
            self.assertEqual(invitation["mesh"]["bridgeToken"], network["bridgeToken"])
            self.assertEqual(invitation["mesh"]["clusterSecret"], network["clusterSecret"])
            self.assertIn(initial['bridges'][0]["seedUrl"], invitation["mesh"]["seeds"])
            joined_c = self.call(c, "mesh-pair", target=ticket)
            self.assertEqual(joined_c["status"], "complete")
            self.assertEqual(self.call(c, "node-list")['bridges'][0]['state'], 'online')
            config_c = read_private_json(c / 'network/bridges.json')['bridges'][0]
            self.assertEqual((config_c["bridge"], config_c["bridgeToken"], config_c["clusterSecret"]),
                             (network["bridge"], network["bridgeToken"], network["clusterSecret"]))
            with self.private_daemon(b):
                boards = [self.call(root, "node-list")["boardId"] for root in roots]
                nodes = [next(row["nodeId"] for row in self.call(root, "node-list")["nodes"] if row["isLocal"])
                         for root in roots]
                self.assertEqual(len(set(boards)), 3)
                self.assertEqual(len(set(nodes)), 3)
                token_a_to_c = self.assert_persisted_peer(a, boards[0], nodes[2], boards[2])
                self.assert_inbound(c, boards[0], nodes[0], token_a_to_c)
                self.assertNotIn(nodes[0], {row["nodeId"] for row in self.call(c, "node-list")["nodes"]})
                self.call(a, 'node-rename', nodeId=nodes[2], nodeAlias='Retained alias')
                self.assertEqual(self.call(a, 'mesh-pair', target=self.call(c, 'mesh-invite')['link'])['status'], 'complete')
                token_c_to_a = self.assert_persisted_peer(c, boards[2], nodes[0], boards[0])
                self.assert_inbound(a, boards[2], nodes[2], token_c_to_a)
                self.assertEqual(self.assert_persisted_peer(a, boards[0], nodes[2], boards[2]), token_a_to_c)
                self.assertEqual(next(row for row in self.call(a, 'node-list')['nodes']
                                      if row['nodeId'] == nodes[2])['alias'], 'Retained alias')

                second = self.call(a, "mesh-invite", direction="bidirectional")["link"]
                joined_b = self.call(b, "mesh-pair", target=second)
                self.assertEqual(joined_b["status"], "complete")
                token_a_to_b = self.assert_persisted_peer(a, boards[0], nodes[1], boards[1])
                token_b_to_a = self.assert_persisted_peer(b, boards[1], nodes[0], boards[0])
                self.assert_inbound(b, boards[0], nodes[0], token_a_to_b)
                self.assert_inbound(a, boards[1], nodes[1], token_b_to_a)
                self.pull_real_board_input(a, b, boards[0], nodes[1], token_a_to_b)

                relay_path = c / 'network/bridges' / config_c['bridgeId'] / 'relay.json'
                relay_c = read_private_json(relay_path)
                before = relay_c["pid"]
                same_mesh = self.call(c, "mesh-pair", target=self.call(b, "mesh-invite", direction="bidirectional")["link"])
                self.assertEqual(same_mesh["status"], "complete")
                after = read_private_json(relay_path)
                self.assertEqual(after["pid"], before)
                self.assertEqual(self.call(c, "node-list")['bridges'][0]['state'], 'online')
                token_c_to_b = self.assert_persisted_peer(c, boards[2], nodes[1], boards[1])
                self.assert_inbound(b, boards[2], nodes[2], token_c_to_b)

                bridge_root = ensure_private_dir(self.directory / 'second-bridge')
                d = self.directory / 'node-d'
                with bridge(bridge_root, test_binary(self)) as other_network, self.private_daemon(d):
                    other = self.call(d, 'mesh-configure', action='add', network=other_network)
                    d_list = self.call(d, 'node-list')
                    d_board = d_list['boardId']
                    d_node = next(row['nodeId'] for row in d_list['nodes'] if row['isLocal'])
                    other_ticket = self.call(d, 'mesh-invite', direction='bidirectional')['link']
                    self.assertEqual(self.call(c, 'mesh-pair', target=other_ticket)['status'], 'complete')
                    self.assertEqual(len(self.call(c, 'node-list')['bridges']), 2)
                    self.assertEqual(read_private_json(relay_path)['pid'], before)
                    with ThreadPoolExecutor(max_workers=2) as pool:
                        first_bridge = pool.submit(self.assert_peer_info, c, boards[2], nodes[0], boards[0])
                        second_bridge = pool.submit(self.assert_persisted_peer, c, boards[2], d_node, d_board)
                        first_bridge.result(timeout=35)
                        second_bridge.result(timeout=35)
                    with self.assertRaises(BoardError) as selection:
                        self.call(c, 'mesh-invite')
                    self.assertEqual(selection.exception.code, 'INVALID_ARGUMENT')
                    self.assertTrue(self.call(c, 'mesh-invite', bridgeId=config_c['bridgeId'])['link'])
                    with self.assertRaises(BoardError) as used:
                        self.call(c, 'mesh-configure', action='remove', bridgeId=config_c['bridgeId'])
                    self.assertEqual(used.exception.code, 'BRIDGE_IN_USE')
                    forged = decode_link(other_ticket, 'hmb-pair') | {'inviteId': str(uuid.uuid4()),
                              'nodeId': nodes[0], 'boardId': boards[0],
                              'pairRoute': f'hmb-pair-{nodes[0]}'}
                    before_config = (c / 'network/bridges.json').read_bytes()
                    credential = node_credential_path(c, nodes[0])
                    held_credential = credential.with_name(credential.name + '.fixture-held')
                    os.replace(credential, held_credential)
                    try:
                        # The missing file bypasses the early credential check, so
                        # the durable outbound bridge binding must reject this.
                        with self.assertRaises(BoardError) as conflict:
                            self.call(c, 'mesh-pair', target=encode_link('hmb-pair', forged))
                    finally:
                        os.replace(held_credential, credential)
                    self.assertEqual(conflict.exception.code, 'PAIRING_CONFLICT')
                    self.assertEqual((c / 'network/bridges.json').read_bytes(), before_config)
                    mismatch = decode_link(other_ticket, 'hmb-pair')
                    mismatch['inviteId'] = str(uuid.uuid4())
                    mismatch['nodeId'], mismatch['boardId'] = str(uuid.uuid4()), str(uuid.uuid4())
                    mismatch['pairRoute'] = 'hmb-pair-' + mismatch['nodeId']
                    mismatch['mesh'] = invitation['mesh'] | {'bridgeToken': 'different-token'}
                    with self.assertRaises(BoardError) as token_error:
                        self.call(c, 'mesh-pair', target=encode_link('hmb-pair', mismatch))
                    self.assertEqual(token_error.exception.code, 'BRIDGE_TOKEN_MISMATCH')

                    # A has both edges with C on the first bridge; a second bridge cannot take either over.
                    a_second = self.call(a, 'mesh-configure', action='add', network=other_network | {
                        'seeds': [other['bridges'][0]['seedUrl']]})
                    grant = read_private_json(a / 'local-node/node-config.json')['boards'][boards[2]]
                    self.assertEqual(grant['bridgeId'], initial['bridgeId'])
                    inbound_conflict = decode_link(other_ticket, 'hmb-pair') | {
                        'inviteId': str(uuid.uuid4()), 'nodeId': nodes[2], 'boardId': boards[2],
                        'pairRoute': f'hmb-pair-{nodes[2]}'}
                    with self.assertRaises(BoardError) as inbound:
                        self.call(a, 'mesh-pair', target=encode_link('hmb-pair', inbound_conflict))
                    self.assertEqual(inbound.exception.code, 'PAIRING_CONFLICT')
                    self.assertEqual(read_private_json(a / 'local-node/node-config.json')['boards'][boards[2]], grant)

                    c_second = next(item for item in read_private_json(c / 'network/bridges.json')['bridges']
                                    if item['bridgeId'] != config_c['bridgeId'])
                    relay_second = read_private_json(c / 'network/bridges' / c_second['bridgeId'] / 'relay.json')
                    wrong_endpoint = NodeEndpoint(nodes[0], relay_second['url'], relay_second['ipcRoot'],
                                                  f'hmb-node-{nodes[0]}')
                    wrong_client = NodeClient(boards[2], {
                        nodes[0]: NodeTarget(token_c_to_a, lambda: wrong_endpoint)}, timeout=3)
                    try:
                        def denied_on_second_bridge():
                            try:
                                wrong_client.call('node_info', {'boardId': boards[2], 'nodeId': nodes[0]})
                            except AdmissionDenied:
                                return True
                            except (BoardError, CCBaseError):
                                return None
                            self.fail('A first-bridge credential was admitted through the second bridge')

                        until(denied_on_second_bridge, timeout=40)
                    finally:
                        wrong_client.close()

                    self.call(c, 'node-revoke', nodeId=d_node)
                    self.call(c, 'mesh-configure', action='remove', bridgeId=c_second['bridgeId'])
                    remaining = self.call(c, 'node-list')['bridges']
                    self.assertEqual([(item['bridgeId'], item['state']) for item in remaining],
                                     [(config_c['bridgeId'], 'online')])
                    self.assertEqual(read_private_json(relay_path)['pid'], before)
                    self.assert_peer_info(c, boards[2], nodes[0], boards[0])
                    self.call(a, 'mesh-configure', action='remove', bridgeId=a_second['bridgeId'])
                with self.assertRaises(BoardError) as mesh_link:
                    self.call(c, "mesh-link")
                self.assertEqual(mesh_link.exception.code, "UNKNOWN_METHOD")
                hmb_mesh = "hmb-mesh://" + other_ticket.split("://", 1)[1]
                for invalid in (hmb_mesh, f"hmb-pair-{nodes[0]}"):
                    with self.subTest(target=invalid):
                        with self.assertRaises(BoardError) as rejected:
                            self.call(c, "mesh-pair", target=invalid)
                        self.assertEqual(rejected.exception.code, "INVALID_ARGUMENT")

            with self.private_daemon(b):
                self.assert_persisted_peer(b, boards[1], nodes[0], boards[0])
                self.assert_peer_info(a, boards[0], nodes[1], boards[1])
                self.assert_inbound(b, boards[0], nodes[0], token_a_to_b)
                self.assert_inbound(b, boards[2], nodes[2], token_c_to_b)
