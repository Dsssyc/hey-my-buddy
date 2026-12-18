"""GET /api/nodes/live topology read: telemetry, pairing, inbound and zero secret leaks."""
from __future__ import annotations

import json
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
            "token": "c" * 64,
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
            "configured": True, "running": True, "boardId": "board-fixture",
            "relayId": f"hmb-node-{local}", "seedUrl": "iroh://seed-fixture",
            "bridgeUrl": "https://user:bridge-secret@bridge.example:443/path?token=bridge-token",
            "peers": [{
                "relay_id": f"hmb-node-{remote}", "status": "Alive", "route_count": 2,
                "connections": [
                    {"lane": "control", "side": "initiator",
                     "selected_path": {"kind": "bridge", "rtt_ms": 48.0, "sent_bytes": 50}},
                    {"lane": "data", "side": "initiator",
                     "selected_path": {"kind": "direct_ipv4", "rtt_ms": 12.5,
                                       "sent_bytes": 100, "received_bytes": 200}},
                ],
                "address": {"iroh": {"endpoint_id": "peer-seed-secret"}},
                "token": "peer-route-secret",
            }],
            "routes": [{"name": "hmb-node-route", "locality": "local"}],
        }
        discovered = [{
            "nodeId": str(uuid.uuid4()), "nodeName": "New laptop", "boardId": str(uuid.uuid4()),
            "platform": "linux", "arch": "x86_64", "contractVersion": "0.84.0",
            "relayRoute": f"hmb-node-{uuid.uuid4()}", "pairRoute": "hmb-pair-fixture",
        }]
        pairing = {"pairingRequests": [
            {"requestId": str(uuid.uuid4()), "nodeId": str(uuid.uuid4()), "nodeName": "Sender",
             "boardId": str(uuid.uuid4()), "direction": "one-way", "sas": "123456",
             "status": "pending", "expiresAt": 1900000000, "side": "incoming"},
            {"requestId": str(uuid.uuid4()), "nodeId": str(uuid.uuid4()), "nodeName": "Receiver",
             "status": "pending", "sas": "654321", "expiresAt": 1900000100, "side": "outgoing"},
        ]}
        mesh = SimpleNamespace(
            discovered_peers=lambda: discovered,
            requests=lambda: pairing,
        )
        board.service.network = SimpleNamespace(mesh=mesh)
        board.service.network_status = lambda: status
        inbound_peers = [{
            "boardId": str(uuid.uuid4()), "peerNodeId": str(uuid.uuid4()),
            "peerNodeName": "Owner", "pairedAt": "2026-12-18T12:00:00Z",
            "state": "active", "activeCount": 1,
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
            "network", "discoveredPeers", "pairingRequests", "inboundPeers",
            "inboundExecutions", "activeExecutionsByNode",
        })
        self.assertEqual(view["network"]["state"], "online")
        self.assertTrue(view["network"]["configured"])
        self.assertEqual(view["network"]["seedUrl"], "iroh://seed-fixture")
        self.assertEqual(view["network"]["bridgeUrl"], "https://bridge.example:443")
        self.assertEqual(view["network"]["peers"], [{
            "relayId": f"hmb-node-{remote}", "nodeId": remote, "status": "Alive",
            "routeCount": 2,
            "selectedPath": {"kind": "direct_ipv4", "rttMs": 12.5,
                             "sentBytes": 100, "receivedBytes": 200},
        }])
        self.assertEqual(view["discoveredPeers"], discovered)
        self.assertEqual(view["pairingRequests"], pairing["pairingRequests"])
        self.assertEqual(view["inboundPeers"], inbound_peers)
        self.assertEqual(view["inboundExecutions"], inbound_executions)
        self.assertEqual(view["activeExecutionsByNode"], {remote: 1})

    def test_offline_live_read_keeps_its_shape(self):
        response = self.browser.get("/api/nodes/live")
        self.assertEqual(response[0], 200, response[2][:400])
        view = json.loads(response[2])
        self.assertFalse(view["network"]["configured"])
        self.assertEqual(view["network"]["state"], "offline")
        self.assertIsNone(view["network"]["seedUrl"])
        self.assertEqual(view["network"]["peers"], [])
        self.assertEqual(view["discoveredPeers"], [])
        self.assertEqual(view["pairingRequests"], [])
        self.assertEqual(view["inboundPeers"], [])
        self.assertEqual(view["inboundExecutions"], [])

    def test_console_command_releases_the_lock_before_remote_user_policy_rpc(self):
        board = self.board_instance
        csrf = self.browser.bootstrap()["csrfToken"]
        entered, release = threading.Event(), threading.Event()
        original = board.service.user_policy_publish

        def blocking(request_json):
            entered.set()
            self.assertTrue(release.wait(10))
            return json.dumps({"published": True, "counts": {}, "duplicate": False})

        board.service.user_policy_publish = blocking
        results = []

        def save():
            results.append(self.browser.command("user_policy_publish", {}, csrf=csrf))

        thread = threading.Thread(target=save)
        thread.start()
        try:
            self.assertTrue(entered.wait(5))
            status, _headers, body = self.browser.get("/api/nodes/live")
            self.assertEqual(status, 200, body[:200])
            status, _headers, body = self.browser.get("/api/console")
            self.assertEqual(status, 200, body[:200])
        finally:
            release.set()
            thread.join(10)
        self.assertEqual(results[0][0], 200, results[0][2][:300])
        board.service.user_policy_publish = original
