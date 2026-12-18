"""Durable replay and expiry boundaries of the unauthenticated pairing state."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch
import uuid

from c_two import error as rpc_error

from hey_my_buddy.blackboard.service.mesh_pairing import MeshPairing, _hash
from hey_my_buddy.errors import BoardError
from hey_my_buddy.protocol.contracts import CONTRACT_VERSION
from hey_my_buddy.protocol.mesh_link import decode_link, encode_link
from support import BoardTestCase


class MeshPairingStateTests(BoardTestCase):
    def setUp(self):
        super().setUp()
        self.now = 1000
        clock = patch("hey_my_buddy.blackboard.service.mesh_pairing.time.time", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.ids = [str(uuid.uuid4()) for _ in range(2)]
        self.boards = [str(uuid.uuid4()) for _ in range(2)]
        self.ledgers = [str(uuid.uuid4()) for _ in range(2)]
        self.grants = [{}, {}]
        self.revoked = [[], []]
        self.commits = [{}, {}]
        self.fail_once = False
        self.nodes = [self.make_node(0), self.make_node(1)]

    def make_node(self, index):
        peer = 1 - index

        def grant(record):
            previous = self.grants[index].get(record["boardId"])
            if previous is not None:
                self.assertEqual(previous["token"], record["token"])
            self.grants[index][record["boardId"]] = record.copy()

        def revoke(board_id):
            self.revoked[index].append(board_id)
            self.grants[index].pop(board_id, None)

        def verify(node_id, token, board_id):
            self.assertEqual((node_id, board_id), (self.ids[peer], self.boards[peer]))
            self.assertEqual(self.grants[peer][self.boards[index]]["token"], token)
            return info(peer)

        def commit(params, _info):
            if self.fail_once:
                self.fail_once = False
                raise BoardError("PAIRING_COMMIT_FAILED", "injected interruption")
            previous = self.commits[index].get(params["nodeId"])
            if previous is not None:
                self.assertEqual(previous["token"], params["token"])
            self.commits[index][params["nodeId"]] = params.copy()

        def info(which):
            return {"nodeId": self.ids[which], "nodeBoardId": self.boards[which],
                    "nodeName": f"node-{which}", "ledgerId": self.ledgers[which],
                    "platform": "test", "arch": "test"}

        node = MeshPairing(self.directory / f"node-{index}", node_id=self.ids[index],
                           board_id=self.boards[index], node_name=lambda: f"node-{index}",
                           network_status=lambda: {"running": True, "seedUrl": "iroh://" + "a" * 64},
                           configure_network=lambda network: network, grant_inbound=grant,
                           revoke_inbound=revoke,
                           verify_node=verify, commit_outbound=commit,
                           upgrading=lambda: False, local_info=lambda: info(index))
        return node

    def request(self):
        request_id = str(uuid.uuid4())
        secret = "a" * 64
        fact = {"requestId": request_id, "challengeHash": _hash(secret),
                "initiatorNodeId": self.ids[0], "initiatorBoardId": self.boards[0],
                "initiatorNodeName": "node-0", "initiatorPlatform": "test", "initiatorArch": "test",
                "bidirectional": False, "contractVersion": CONTRACT_VERSION}
        return fact, {"requestId": request_id, "challengeSecret": secret}

    def claim(self, invite, index=0):
        return {"inviteId": invite["inviteId"], "inviteSecret": invite["inviteSecret"],
                "initiatorNodeId": self.ids[index], "initiatorBoardId": self.boards[index],
                "initiatorNodeName": f"node-{index}", "initiatorPlatform": "test",
                "initiatorArch": "test", "bidirectional": False, "contractVersion": CONTRACT_VERSION}

    def test_discovery_includes_peers_beyond_first_batch_and_ignores_a_lost_route(self):
        node = self.nodes[0]
        identities = [str(uuid.uuid4()) for _ in range(21)]
        routes = [f"hmb-pair-{identity}" for identity in identities]
        node.network_status = lambda: {"running": True, "routes": [
            {"name": route, "locality": "peer"} for route in routes]}

        def preview(route, _method, _fact):
            identity = route.removeprefix("hmb-pair-")
            if identity == identities[0]:
                raise rpc_error.CCBaseError("route disappeared")
            return {"nodeId": identity, "boardId": str(uuid.uuid4()), "nodeName": "test",
                    "platform": "test", "arch": "test", "contractVersion": CONTRACT_VERSION,
                    "relayRoute": f"hmb-node-{identity}"}

        node._rpc = preview
        found = node.discover()["discoveredPeers"]
        self.assertEqual({item["nodeId"] for item in found}, set(identities[1:]))

    def test_requests_separate_incoming_and_outgoing_sides_with_expiry(self):
        responder = self.nodes[1]
        fact, _ = self.request()
        responder._in_request_pair(fact)
        preview = responder._identity()
        self.nodes[0]._rpc = lambda route, method, payload: (
            preview if method == "preview" else {"status": "pending"})
        outgoing = self.nodes[0].pair(f"hmb-pair-{self.ids[1]}")
        incoming = next(row for row in responder.requests()["pairingRequests"]
                        if row["requestId"] == fact["requestId"])
        sent = next(row for row in self.nodes[0].requests()["pairingRequests"]
                    if row["requestId"] == outgoing["requestId"])
        self.assertEqual(incoming["side"], "incoming")
        self.assertEqual(sent["side"], "outgoing")
        self.assertEqual(incoming["expiresAt"], 1180)
        self.assertEqual(sent["expiresAt"], outgoing["expiresAt"])
        self.assertEqual(sent["sas"], outgoing["sas"])

    def test_mesh_link_rejects_non_string_seeds_at_the_boundary(self):
        mesh = {"v": 1, "bridge": "https://bridge.test", "bridgeToken": "token",
                "clusterSecret": "a" * 64, "seeds": [[]]}
        with self.assertRaisesRegex(ValueError, "mesh seeds"):
            encode_link("hmb-mesh", mesh)

    def test_interactive_expiry_replay_and_pruning(self):
        responder = self.nodes[1]
        fact, completion = self.request()
        responder._in_request_pair(fact)
        responder.approve(fact["requestId"])
        self.now = 1180
        with self.assertRaises(BoardError) as expired:
            responder._in_complete_pair(completion)
        self.assertEqual(expired.exception.code, "PAIRING_NOT_APPROVED")
        self.assertEqual(self.grants[1], {})

        self.now = 1200
        fact, completion = self.request()
        responder._in_request_pair(fact)
        responder.approve(fact["requestId"])
        original = responder._in_complete_pair(completion)
        self.assertEqual(original["token"], self.grants[1][self.boards[0]]["token"])
        self.assertEqual(self.grants[1][self.boards[0]]["pairedAt"], "1970-01-01T00:20:00Z")
        self.nodes[1] = responder = self.make_node(1)
        self.assertEqual(responder._in_complete_pair(completion), original)
        self.now += 60
        with self.assertRaises(BoardError) as replay:
            responder._in_complete_pair(completion)
        self.assertEqual(replay.exception.code, "PAIRING_NOT_FOUND")
        responder._prune()
        self.assertNotIn(fact["requestId"], responder._state["incoming"])

    def test_pending_capacity_and_interrupted_completion_recover(self):
        responder = self.nodes[1]
        for _ in range(16):
            fact, _ = self.request()
            responder._in_request_pair(fact)
        with self.assertRaises(BoardError) as full:
            responder._in_request_pair(self.request()[0])
        self.assertEqual(full.exception.code, "PAIRING_BUSY")
        self.now += 180
        fact, completion = self.request()
        responder._in_request_pair(fact)
        responder.approve(fact["requestId"])
        self.fail_once = True
        # An interrupted reciprocal commit leaves the same inbound credential durable.
        completion.update({"reverseToken": "b" * 64,
                           "reverseRelayRoute": f"hmb-node-{self.ids[0]}",
                           "reverseInputRoute": f"hmb-board-input-{self.boards[0]}"})
        responder._state["incoming"][fact["requestId"]]["bidirectional"] = True
        responder._save()
        self.grants[0][self.boards[1]] = {"token": "b" * 64}
        with self.assertRaises(BoardError):
            responder._in_complete_pair(completion)
        first_token = self.grants[1][self.boards[0]]["token"]
        responder = self.make_node(1)
        self.assertEqual(responder._in_complete_pair(completion)["token"], first_token)

    def test_invite_first_claimant_expiry_and_capacity(self):
        inviter = self.nodes[1]
        tickets = [decode_link(inviter.invite()["link"], "hmb-pair") for _ in range(32)]
        with self.assertRaises(BoardError) as full:
            inviter.invite()
        self.assertEqual(full.exception.code, "PAIRING_BUSY")
        first = self.claim(tickets[0])
        rival = first | {"initiatorNodeId": str(uuid.uuid4()),
                         "initiatorBoardId": str(uuid.uuid4())}
        rendezvous = Barrier(2)

        def claim(fact):
            rendezvous.wait()
            try:
                return fact, inviter._in_claim_invite(fact), None
            except BoardError as error:
                return fact, None, error

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(claim, (first, rival)))
        success = [item for item in results if item[2] is None]
        refused = [item for item in results if item[2] is not None]
        self.assertEqual((len(success), len(refused)), (1, 1))
        self.assertEqual(refused[0][2].code, "PAIRING_INVITE_CLAIMED")
        first, response, _ = success[0]
        self.assertEqual(inviter._in_claim_invite(first), response)
        inviter = self.make_node(1)
        self.assertEqual(inviter._in_claim_invite(first), response)
        self.now += 60
        with self.assertRaises(BoardError) as late:
            inviter._in_claim_invite(first)
        self.assertEqual(late.exception.code, "PAIRING_INVITE_EXPIRED")
        inviter.invite()
        self.now = 1600
        with self.assertRaises(BoardError) as expired:
            inviter._in_claim_invite(self.claim(tickets[1]))
        self.assertEqual(expired.exception.code, "PAIRING_INVITE_EXPIRED")

    def test_bidirectional_complete_revokes_inbound_on_definite_refusal_only(self):
        initiator = self.nodes[0]
        peer_info = {"nodeId": self.ids[1], "nodeName": "node-1", "boardId": self.boards[1],
                     "platform": "test", "arch": "test", "contractVersion": CONTRACT_VERSION}
        request_id = str(uuid.uuid4())
        secret = "c" * 64
        initiator._state["outgoing"][request_id] = {
            "requestId": request_id, "mode": "interactive", "direction": "bidirectional",
            "route": f"hmb-pair-{self.ids[1]}", "peer": peer_info, "sas": "123456",
            "challengeSecret": secret, "challengeHash": _hash(secret),
            "initiatorToken": "d" * 64, "initiatorNodeName": "node-0",
            "initiatorPlatform": "test", "initiatorArch": "test",
            "status": "pending", "createdAt": self.now, "expiresAt": self.now + 300,
        }
        initiator._save()

        def fail_transport(_route, method, _fact):
            if method == "poll_pair":
                return {"status": "approved"}
            raise BoardError("C4_UNAVAILABLE", "temporary link drop")

        initiator._rpc = fail_transport
        with self.assertRaises(BoardError) as dropped:
            initiator.complete(request_id)
        self.assertEqual(dropped.exception.code, "C4_UNAVAILABLE")
        self.assertIn(self.boards[1], self.grants[0])
        self.assertEqual(self.revoked[0], [])
        self.assertEqual(initiator._state["outgoing"][request_id]["status"], "completing")

        def fail_refused(_route, method, _fact):
            if method == "poll_pair":
                return {"status": "approved"}
            raise BoardError("PAIRING_INVITE_EXPIRED", "expired")

        initiator._rpc = fail_refused
        with self.assertRaises(BoardError) as refused:
            initiator.complete(request_id)
        self.assertEqual(refused.exception.code, "PAIRING_INVITE_EXPIRED")
        self.assertEqual(self.revoked[0], [self.boards[1]])
        self.assertNotIn(self.boards[1], self.grants[0])
        self.assertEqual(initiator._state["outgoing"][request_id]["status"], "expired")
