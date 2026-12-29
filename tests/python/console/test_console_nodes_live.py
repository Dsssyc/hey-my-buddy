"""GET /api/nodes/live topology read: telemetry, pairing, inbound and zero secret leaks."""
from __future__ import annotations

import json
from pathlib import Path
import threading
import uuid
from types import SimpleNamespace
from unittest import mock

from console.test_console import ConsoleTestCase
from support import FIXTURE_NODE_ID


class ConsoleNodesLiveTests(ConsoleTestCase):
    require_login = False

    def setUp(self):
        super().setUp()
        self.board_instance = self.board()
        self._stated, self.browser = self.open_console(self.board_instance)

    def test_live_topology_is_independent_of_the_snapshot_cache_and_hides_secrets(self):
        board = self.board_instance
        remote = str(uuid.uuid4())
        board.store.pair_node({
            "nodeId": remote, "nodeName": "Laptop", "relayRoute": f"hmb-node-{remote}",
            "token": "c" * 64, "bridgeId": "00000000-0000-4000-8000-0000000000bb",
        }, {"nodeName": "Laptop", "platform": "darwin", "arch": "arm64", "ledgerId": str(uuid.uuid4())})
        run = board.submit_execution(requestId="live-active", task="live", adapter="command",
                                     argv=["true"], cwd=str(self.workdir("live")), expectedSeconds=30)
        now = board.store.now()
        with board.store.db.write() as db:
            db.execute(
                "INSERT INTO attempts(node_id,attempt_id,task_id,generation,nonce_verifier,execution_state,"
                " adapter,created_at,updated_at) VALUES(?,?,?,1,'fixture','executing','command',?,?)",
                (remote, str(uuid.uuid4()), run["task"]["runId"], now, now))

        local = board.store.list_nodes()[0]["nodeId"]
        token_secret = "d" * 64
        status = {
            "bridgeId": "00000000-0000-4000-8000-0000000000bb", "label": "work",
            "configured": True, "state": "online", "lastError": None,
            "relayId": f"hmb-node-{local}", "seedUrl": "iroh://seed-fixture",
            "bridgeUrl": "https://user:bridge-secret@bridge.example:443/path?token=bridge-token",
            "peers": [{
                "relay_id": f"hmb-node-{remote}", "status": "Alive", "route_count": 2,
                "connections": [
                    {"lane": "control", "side": "initiator",
                     "stats": {"udp_tx_bytes": 50, "udp_rx_bytes": 60},
                     "paths": [
                         {"path_id": 0, "kind": "direct_ipv4", "selected": True, "rtt_ms": 5.0, "sent_bytes": 40},
                     ]},
                    {"lane": "data", "side": "initiator",
                     "stats": {"udp_tx_bytes": 100, "udp_rx_bytes": 200},
                     "paths": [
                         {"path_id": 0, "kind": "direct_ipv4", "selected": False, "rtt_ms": 1.0, "sent_bytes": 999},
                         {"path_id": 1, "kind": "direct_ipv4", "selected": True, "rtt_ms": 12.5, "sent_bytes": 80},
                         {"path_id": 2, "kind": "bridge", "selected": False, "rtt_ms": 140.0, "sent_bytes": 20},
                     ]},
                ],
                "address": {"iroh": {"endpoint_id": "peer-seed-secret"}},
                "token": "peer-route-secret",
            }],
            "routes": [{"name": "hmb-node-route", "locality": "local"}],
        }
        invitation = {'inviteId': str(uuid.uuid4()), 'bridgeId': status['bridgeId'],
                      'direction': 'one-way', 'expiresAt': 2000000000}
        board.service.network = SimpleNamespace(
            mesh=SimpleNamespace(active_invites=lambda: [invitation]),
            scheduler=SimpleNamespace(auth_revoked_node_ids=lambda: [remote]),
        )
        board.service.network_status = lambda: {"boardId": "board-fixture", "bridges": [status]}
        node_list = board.call('node_list', {})
        for secret in ('bridge-secret', 'bridge-token', 'peer-route-secret', 'peer-seed-secret'):
            self.assertNotIn(secret, json.dumps(node_list))
        inbound_peers = [{
            "boardId": str(uuid.uuid4()), "peerNodeId": str(uuid.uuid4()),
            "peerNodeName": "Owner", "pairedAt": "2026-12-18T12:00:00Z",
            "state": "active", "activeCount": 1, "bridgeId": status['bridgeId'],
        }]
        inbound_executions = [{
            "boardId": str(uuid.uuid4()), "nodeId": local, "taskId": str(uuid.uuid4()),
            "attemptId": str(uuid.uuid4()), "generation": 1, "status": "running",
            "sourceNodeName": "Owner", "displayHarness": "codex", "displayModel": "gpt-5-codex",
        }]
        board.service.node = SimpleNamespace(
            list_inbound_peers=lambda: inbound_peers,
            list_inbound_attempts=lambda *, limit=100: inbound_executions,
        )
        with mock.patch.object(board.console.read_cache, "serve",
                               side_effect=AssertionError("live read must bypass the console cache")):
            response = self.browser.get("/api/nodes/live")
        self.assertEqual(response[0], 200, response[2][:400])
        self.assertEqual(response[1]["cache-control"], "no-store")
        body = response[2]
        for secret in (token_secret, "bridge-secret", "bridge-token", "peer-route-secret",
                       "peer-seed-secret"):
            self.assertNotIn(secret.encode(), body)
        view = json.loads(body)
        self.assertEqual(set(view), {
            "boardId", "bridges", "c4", "inboundPeers", "inboundExecutions", "activeExecutionsByNode",
            "activeInvites", "authRevokedNodeIds", "workspaceRoot",
        })
        self.assertIsNone(view["workspaceRoot"])
        bridge = view['bridges'][0]
        self.assertEqual(bridge["state"], "online")
        self.assertTrue(bridge["configured"])
        self.assertEqual(bridge["seedUrl"], "iroh://seed-fixture")
        self.assertEqual(bridge["bridgeUrl"], "https://bridge.example:443")
        self.assertEqual(bridge["peers"], [{
            "relayId": f"hmb-node-{remote}", "nodeId": remote, "status": "Alive",
            "routeCount": 2,
            "selectedPath": {"kind": "direct_ipv4", "rttMs": 12.5,
                             "sentBytes": 100, "receivedBytes": 200},
        }])
        self.assertEqual(view["inboundPeers"], inbound_peers)
        self.assertEqual(view["inboundExecutions"], inbound_executions)
        self.assertEqual(view["activeExecutionsByNode"], {remote: 1})
        self.assertEqual(view["activeInvites"], [invitation])
        self.assertEqual(view["authRevokedNodeIds"], [remote])

    def test_offline_live_read_keeps_its_shape(self):
        response = self.browser.get("/api/nodes/live")
        self.assertEqual(response[0], 200, response[2][:400])
        view = json.loads(response[2])
        self.assertEqual(view["bridges"], [])
        self.assertEqual(set(view['c4']), {'available', 'version', 'pinnedVersion', 'minimumVersion', 'source'})
        self.assertEqual(view["inboundPeers"], [])
        self.assertEqual(view["inboundExecutions"], [])
        self.assertEqual(view["activeInvites"], [])
        self.assertEqual(view["authRevokedNodeIds"], [])

    def test_workspace_root_command_and_live_read_use_only_the_local_node(self):
        board = self.board_instance
        csrf = self.browser.bootstrap()["csrfToken"]
        default = str(self.workdir("default-workspaces"))
        external = str(self.workdir("new-workspaces"))
        configured = None

        def workspace_root(**params):
            nonlocal configured
            if "path" in params:
                configured = params["path"]
            return {"workspaceRoot": configured, "defaultRoot": default, "defaultCacheRoot": str(Path(default) / "r"),
                    "windowsUtf16Units": 100, "windowsRemainingUnits": 159, "warnings": []}

        root = mock.Mock(side_effect=workspace_root)
        board.service.node = SimpleNamespace(workspace_root=root)
        for path in (external, None):
            with self.subTest(path=path):
                status, _, body = self.browser.command("node_workspace_root", {"path": path}, csrf=csrf)
                self.assertEqual(status, 200, body)
                reply = json.loads(body)["result"]
                self.assertEqual(reply["workspaceRoot"], path)
                status, _, body = self.browser.get("/api/nodes/live")
                self.assertEqual(status, 200, body)
                self.assertEqual(json.loads(body)["workspaceRoot"], reply)
        self.assertEqual(root.call_args_list, [mock.call(path=external), mock.call(), mock.call(path=None), mock.call()])

    def test_console_network_commands_leave_reads_available(self):
        board = self.board_instance
        csrf = self.browser.bootstrap()["csrfToken"]
        for operation, params in (
            ("user_policy_publish", {}),
            ("macro_task_delete", {"macroTaskId": "macro-fixture", "microTaskCount": 0, "confirm": True}),
            ("node_workspace_root", {"path": None}),
        ):
            with self.subTest(operation=operation):
                entered, release = threading.Event(), threading.Event()
                results = []

                def blocking(request_json):
                    entered.set()
                    self.assertTrue(release.wait(10))
                    return json.dumps({"result": {}})

                with mock.patch.object(board.service, operation, side_effect=blocking):
                    thread = threading.Thread(
                        target=lambda: results.append(self.browser.command(operation, params, csrf=csrf)))
                    thread.start()
                    try:
                        self.assertTrue(entered.wait(5))
                        self.assertTrue(board.console._lock.acquire(blocking=False))
                        board.console._lock.release()
                        self.assertEqual(self.browser.get("/api/nodes/live")[0], 200)
                        self.assertEqual(self.browser.get("/api/console")[0], 200)
                    finally:
                        release.set()
                        thread.join(10)
                self.assertEqual(results[0][0], 200, results[0][2])
