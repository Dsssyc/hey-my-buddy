"""Ticket-only personal-mesh pairing state, same-mesh reuse and conflict bounds."""
import base64
from contextlib import nullcontext
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch
import uuid

from hey_my_buddy.blackboard.service.mesh_pairing import MeshPairing, _hash
from hey_my_buddy.errors import BoardError
from hey_my_buddy.json_codec import canonical_json
from hey_my_buddy.protocol.c4_relay import node_credential_path, read_private_json, write_private_json
from hey_my_buddy.protocol.contracts import CONTRACT_VERSION
from hey_my_buddy.protocol.mesh_link import decode_link, encode_link
from support import BoardTestCase


def network_config_path(state):
    return state / 'network' / 'fixture-config.json'


class MeshPairingStateTests(BoardTestCase):
    def setUp(self):
        super().setUp()
        self.now = 1000
        clock = patch("hey_my_buddy.blackboard.service.mesh_pairing.time.time", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        self.ids = [str(uuid.uuid4()) for _ in range(2)]
        self.boards = [str(uuid.uuid4()) for _ in range(2)]
        self.bridge_ids = [str(uuid.uuid4()) for _ in range(2)]
        self.ledgers = [str(uuid.uuid4()) for _ in range(2)]
        self.grants = [{}, {}]
        self.revoked = [[], []]
        self.commits = [{}, {}]
        self.configured = [[], []]
        self.fail_once = False
        self.statuses = [
            {"running": False, "seedUrl": None, "configured": False, "peers": []},
            {"running": False, "seedUrl": None, "configured": False, "peers": []},
        ]
        self.nodes = [self.make_node(0), self.make_node(1)]

    def info(self, which):
        return {"nodeId": self.ids[which], "nodeBoardId": self.boards[which],
                "nodeName": f"node-{which}", "ledgerId": self.ledgers[which],
                "platform": "test", "arch": "test"}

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

        def verify(node_id, token, board_id, bridge_id):
            self.assertEqual(bridge_id, self.bridge_ids[index])
            self.assertEqual((node_id, board_id), (self.ids[peer], self.boards[peer]))
            self.assertEqual(self.grants[peer][self.boards[index]]["token"], token)
            return self.info(peer)

        def commit(params, _info):
            if self.fail_once:
                self.fail_once = False
                raise BoardError("PAIRING_COMMIT_FAILED", "injected interruption")
            previous = self.commits[index].get(params["nodeId"])
            if previous is not None:
                self.assertEqual(previous["token"], params["token"])
            self.commits[index][params["nodeId"]] = params.copy()
            write_private_json(node_credential_path(self.directory / f'node-{index}', params['nodeId']), params)

        def configure(network):
            self.configured[index].append(dict(network))
            write_private_json(network_config_path(self.directory / f"node-{index}"),
                               network | {"relayId": f"hmb-node-{self.ids[index]}", "bridgeId": self.bridge_ids[index]})
            self.statuses[index].update(configured=True, running=True, seedUrl=network["seeds"][0])
            return self.network_status(index)

        owner = self

        class Bridges:
            def pin(self, _bridge_id):
                return nullcontext()

            def configs(self):
                try:
                    return [read_private_json(network_config_path(owner.directory / f"node-{index}"))]
                except FileNotFoundError:
                    if owner.statuses[index]['running']:
                        return [{'bridgeId': owner.bridge_ids[index], 'relayId': f'hmb-node-{owner.ids[index]}', 'seeds': []}]
                    return []

            def select(self, bridge_id=None):
                if not self.configs():
                    raise BoardError('C4_UNAVAILABLE', 'No bridge')
                return bridge_id or owner.bridge_ids[index]

            def config(self, _bridge_id):
                return self.configs()[0]

            def status(self):
                return [owner.network_status(index) | {'bridgeId': owner.bridge_ids[index],
                        'state': 'online' if owner.statuses[index]['running'] else 'offline'}]

            def add(self, network):
                configure(network)
                return owner.bridge_ids[index]

            def merge_seeds(self, _bridge_id, seeds):
                config = self.configs()[0]
                config['seeds'] = list(dict.fromkeys([*config.get('seeds', []), *seeds]))
                write_private_json(network_config_path(owner.directory / f'node-{index}'), config)

            def remove(self, _bridge_id):
                network_config_path(owner.directory / f'node-{index}').unlink(missing_ok=True)

        return MeshPairing(self.directory / f"node-{index}", node_id=self.ids[index],
                           board_id=self.boards[index], node_name=lambda: f"node-{index}",
                           bridges=Bridges(), conflict=lambda *_: None, grant_inbound=grant,
                           revoke_inbound=revoke, list_inbound=lambda: list(self.grants[index].values()),
                           verify_node=verify, commit_outbound=commit,
                           upgrading=lambda: False, local_info=lambda: self.info(index))

    def network_status(self, index):
        return self.statuses[index] | {"relayId": f"hmb-node-{self.ids[index]}"}

    def default_seed(self, index):
        return f"iroh://{'a' * 32 if index == 0 else 'b' * 32}"

    def running(self, index, *, seed=None):
        self.statuses[index].update(running=True, seedUrl=seed or self.default_seed(index))
        return self.nodes[index]

    def bridge_config(self, index, bridge="https://bridge.test", token="bridge-token",
                      secret="c" * 64, seeds=None):
        config = {"bridge": bridge, "bridgeToken": token, "clusterSecret": secret,
                  "seeds": [seeds or self.default_seed(index)],
                  "relayId": f"hmb-node-{self.ids[index]}", "bridgeId": self.bridge_ids[index]}
        write_private_json(network_config_path(self.directory / f"node-{index}"), config)
        self.statuses[index].update(configured=True, running=True,
                                    seedUrl=config["seeds"][0])
        return config

    def forward(self, source, target, *, fail=None):
        def rpc(_bridge_id, route, method, fact):
            if fail is not None:
                fail(route, method, fact)
            if route != f"hmb-pair-{self.ids[target]}":
                raise AssertionError(f"unexpected route {route}")
            if method == "preview":
                return self.nodes[target]._in_preview({}, bridge_id=self.bridge_ids[target])
            if method == "claim_invite":
                return self.nodes[target]._in_claim_invite(fact, bridge_id=self.bridge_ids[target])
            raise AssertionError(f"unexpected method {method}")
        self.nodes[source]._rpc = rpc

    def claim_fact(self, ticket, *, index=0):
        fact = decode_link(ticket, "hmb-pair")
        request = {"inviteId": fact["inviteId"], "inviteSecret": fact["inviteSecret"],
                   "initiatorNodeId": self.ids[index], "initiatorBoardId": self.boards[index],
                   "initiatorNodeName": f"node-{index}", "initiatorPlatform": "test",
                   "initiatorArch": "test", "direction": fact['direction'],
                   "contractVersion": CONTRACT_VERSION, "reverseToken": "b" * 64,
                   "reverseRelayRoute": f"hmb-node-{self.ids[index]}",
                   "reverseInputRoute": f"hmb-board-input-{self.boards[index]}"}
        return request

    def test_invite_embeds_mesh_only_when_bridged(self):
        self.bridge_config(0)
        self.statuses[0]["peers"] = [
            {"status": "Alive", "relay_id": f"hmb-node-{uuid.uuid4()}",
             "address": {"iroh": {"endpoint_id": "d" * 32}}},
            {"status": "Dead", "relay_id": f"hmb-node-{uuid.uuid4()}",
             "address": {"iroh": {"endpoint_id": "e" * 32}}},
        ]
        ticket = self.nodes[0].invite()["link"]
        invitation = decode_link(ticket, "hmb-pair")
        self.assertEqual(invitation["mesh"], {
            "v": 1, "bridge": "https://bridge.test", "bridgeToken": "bridge-token",
            "clusterSecret": "c" * 64,
            "seeds": [f"iroh://{'a' * 32}", f"iroh://{'d' * 32}"],
        })
        self.assertEqual(invitation["seedUrl"], f"iroh://{'a' * 32}")

        self.running(1)
        seed_only = self.nodes[1].invite()["link"]
        plain = decode_link(seed_only, "hmb-pair")
        self.assertNotIn("mesh", plain)
        self.assertEqual(plain["seedUrl"], f"iroh://{'b' * 32}")

        with self.assertRaisesRegex(ValueError, "mesh seeds"):
            invalid = dict(invitation)
            invalid["mesh"] = {**invitation["mesh"], "seeds": [[]]}
            encode_link("hmb-pair", invalid)
        with self.assertRaisesRegex(ValueError, "unknown mesh link scheme"):
            encode_link("hmb-mesh", invitation["mesh"])
        with self.assertRaises(TypeError):
            self.nodes[0].invite(includeMesh=True)
        with self.assertRaises(ValueError):
            encode_link("hmb-pair", invitation | {"extra": True})

    def test_pair_rejects_raw_routes_and_hmb_mesh_links(self):
        self.bridge_config(1)
        self.running(1)
        ticket = self.nodes[1].invite()["link"]
        mesh_fact = decode_link(ticket, "hmb-pair")["mesh"]
        mesh_link = "hmb-mesh://" + base64.urlsafe_b64encode(
            canonical_json(mesh_fact).encode()).rstrip(b"=").decode()
        for target in (f"hmb-pair-{self.ids[1]}", mesh_link, "hmb-pair://not-a-ticket", 12):
            with self.subTest(target=target):
                with self.assertRaises(BoardError) as failed:
                    self.nodes[0].pair(target)
                self.assertEqual(failed.exception.code, "INVALID_ARGUMENT")
        with self.assertRaises(ValueError):
            decode_link(mesh_link, "hmb-mesh")
        with self.assertRaises(ValueError):
            decode_link(mesh_link, "hmb-pair")
        with self.assertRaises(BoardError) as direction:
            self.nodes[1].invite(direction="sideways")
        self.assertEqual(direction.exception.code, "INVALID_ARGUMENT")

    def test_unconfigured_node_joins_mesh_and_pairs_from_ticket(self):
        self.bridge_config(1)
        ticket = self.nodes[1].invite()["link"]
        self.forward(0, 1)
        result = self.nodes[0].pair(ticket)
        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["peer"]["nodeId"], self.ids[1])
        self.assertEqual(len(self.configured[0]), 1)
        mesh = decode_link(ticket, "hmb-pair")["mesh"]
        self.assertEqual(self.configured[0][0], {key: mesh[key] for key in
                                                ("bridge", "bridgeToken", "clusterSecret", "seeds")})
        self.assertEqual(read_private_json(network_config_path(self.directory / "node-0"))
                         ["clusterSecret"], "c" * 64)
        self.assertEqual(self.commits[1][self.ids[0]]["token"],
                         self.grants[0][self.boards[1]]["token"])
        self.assertEqual(self.commits[0], {})
        self.assertEqual(self.grants[1], {})

    def test_same_mesh_reuses_running_relay_without_configuring(self):
        self.bridge_config(0)
        self.bridge_config(1, seeds=f"iroh://{'e' * 32}")
        ticket = self.nodes[1].invite()["link"]
        self.forward(0, 1)
        result = self.nodes[0].pair(ticket)
        self.assertEqual(result["status"], "complete")
        self.assertEqual(self.configured[0], [])
        config = read_private_json(network_config_path(self.directory / "node-0"))
        self.assertEqual((config["bridge"], config["bridgeToken"], config["clusterSecret"]),
                         ("https://bridge.test", "bridge-token", "c" * 64))
        self.assertIn(f"iroh://{'e' * 32}", config["seeds"])
        self.assertTrue(self.statuses[0]["running"])
        self.assertEqual(self.commits[1][self.ids[0]]["token"],
                         self.grants[0][self.boards[1]]["token"])

    def test_invite_replacement_revoke_and_first_claimant_replay(self):
        self.running(1)
        inviter = self.nodes[1]
        old = inviter.invite()
        active = inviter.invite(direction='bidirectional')
        self.assertEqual(inviter.active_invites(), [{key: active[key] for key in ('inviteId', 'bridgeId', 'direction', 'expiresAt')}])
        self.assertFalse(inviter.revoke_invite(old['inviteId'])['revoked'])
        self.assertNotIn(decode_link(active['link'], 'hmb-pair')['inviteSecret'], inviter.path.read_text())
        first = self.claim_fact(active['link'])
        self.grants[0][self.boards[1]] = {'token': first['reverseToken']}
        rival = first | {"initiatorNodeName": "other name"}
        rendezvous = Barrier(2)

        def claim(fact):
            rendezvous.wait()
            try:
                return fact, inviter._in_claim_invite(fact, bridge_id=self.bridge_ids[1]), None
            except BoardError as error:
                return fact, None, error

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(claim, (first, rival)))
        success = [item for item in results if item[2] is None]
        refused = [item for item in results if item[2] is not None]
        self.assertEqual((len(success), len(refused)), (1, 1))
        self.assertEqual(refused[0][2].code, "PAIRING_INVITE_CLAIMED")
        first, response, _ = success[0]
        self.assertFalse(inviter.revoke_invite(active['inviteId'])['revoked'])
        self.assertEqual(inviter.active_invites(), [])
        replacement = inviter.invite()
        self.assertTrue(inviter.revoke_invite(replacement['inviteId'])['revoked'])
        self.assertFalse(inviter.revoke_invite(replacement['inviteId'])['revoked'])
        self.assertEqual(inviter._in_claim_invite(first, bridge_id=self.bridge_ids[1]), response)
        self.nodes[1] = inviter = self.make_node(1)
        self.assertEqual(inviter._in_claim_invite(first, bridge_id=self.bridge_ids[1]), response)
        self.assertNotIn("sas", response)
        self.now += 60
        with self.assertRaises(BoardError) as late:
            inviter._in_claim_invite(first, bridge_id=self.bridge_ids[1])
        self.assertEqual(late.exception.code, "PAIRING_INVITE_EXPIRED")
        expiry = inviter.invite()
        self.now = expiry['expiresAt']
        with self.assertRaises(BoardError) as expired:
            inviter._in_claim_invite(self.claim_fact(expiry['link'], index=0), bridge_id=self.bridge_ids[1])
        self.assertEqual(expired.exception.code, "PAIRING_INVITE_EXPIRED")
        self.now = expiry['expiresAt']
        self.assertEqual(inviter.active_invites(), [])
        self.assertFalse(inviter.revoke_invite(expiry['inviteId'])['revoked'])

    def test_one_way_can_be_upgraded_by_reverse_one_way_without_rotating_credentials(self):
        self.bridge_config(0)
        self.bridge_config(1)
        self.forward(1, 0)
        self.forward(0, 1)
        self.nodes[1].pair(self.nodes[0].invite()['link'])
        original = self.commits[0][self.ids[1]].copy()
        original_grant = self.grants[1][self.boards[0]].copy()
        self.assertNotIn(self.ids[0], self.commits[1])
        self.assertNotIn(self.boards[1], self.grants[0])
        self.nodes[0].pair(self.nodes[1].invite()['link'])
        self.assertEqual(self.commits[0][self.ids[1]], original)
        self.assertEqual(self.grants[1][self.boards[0]], original_grant)
        self.assertEqual(self.commits[1][self.ids[0]]['token'], self.grants[0][self.boards[1]]['token'])
        with self.assertRaises(BoardError) as conflict:
            self.nodes[1].pair(self.nodes[0].invite()['link'])
        self.assertEqual(conflict.exception.code, 'PAIRING_CONFLICT')

    def test_claim_cannot_change_link_direction(self):
        self.running(1)
        ticket = self.nodes[1].invite()['link']
        request = self.claim_fact(ticket) | {'direction': 'bidirectional'}
        with self.assertRaises(BoardError) as error:
            self.nodes[1]._in_claim_invite(request, bridge_id=self.bridge_ids[1])
        self.assertEqual(error.exception.code, 'INVALID_ARGUMENT')
        self.assertEqual(self.nodes[1].active_invites()[0]['direction'], 'one-way')

    def test_one_way_response_cannot_give_joiner_an_outbound_credential(self):
        self.bridge_config(0)
        self.bridge_config(1)
        ticket = self.nodes[1].invite()['link']
        self.nodes[0]._rpc = lambda bridge, route, method, fact: (
            self.nodes[1]._in_preview({}, bridge_id=self.bridge_ids[1]) if method == 'preview'
            else {'nodeBoardId': self.boards[1], 'relayRoute': f'hmb-node-{self.ids[1]}', 'token': 'a' * 64})
        with self.assertRaises(BoardError) as error:
            self.nodes[0].pair(ticket)
        self.assertEqual(error.exception.code, 'NODE_IDENTITY_MISMATCH')
        self.assertNotIn(self.boards[1], self.grants[0])
        self.assertEqual(self.commits[0], {})

    def test_definite_refusal_removes_pregrant_and_new_bridge(self):
        self.bridge_config(1)
        ticket = self.nodes[1].invite()['link']
        self.nodes[0]._rpc = lambda bridge, route, method, fact: (
            self.nodes[1]._in_preview({}, bridge_id=self.bridge_ids[1]) if method == 'preview'
            else (_ for _ in ()).throw(BoardError('PAIRING_INVITE_INVALID', 'refused')))
        with self.assertRaises(BoardError) as error:
            self.nodes[0].pair(ticket)
        self.assertEqual(error.exception.code, 'PAIRING_INVITE_INVALID')
        self.assertEqual(self.revoked[0], [self.boards[1]])
        self.assertNotIn(self.boards[1], self.grants[0])
        self.assertFalse(network_config_path(self.directory / 'node-0').exists())

    def test_existing_inbound_conflicts_without_overwriting_it(self):
        self.bridge_config(0)
        self.bridge_config(1)
        existing = {'boardId': self.boards[1], 'state': 'active', 'token': 'a' * 64}
        self.grants[0][self.boards[1]] = existing.copy()
        with self.assertRaises(BoardError) as error:
            self.nodes[0].pair(self.nodes[1].invite()['link'])
        self.assertEqual(error.exception.code, 'PAIRING_CONFLICT')
        self.assertEqual(self.grants[0][self.boards[1]], existing)
        self.assertEqual(self.revoked[0], [])

    def test_bidirectional_claim_recovers_an_interrupted_reciprocal_commit(self):
        self.running(1)
        ticket = self.nodes[1].invite(direction='bidirectional')["link"]
        request = self.claim_fact(ticket, index=0)
        self.grants[0][self.boards[1]] = {"token": "b" * 64}
        inviter = self.nodes[1]
        self.fail_once = True
        with self.assertRaises(BoardError) as failed:
            inviter._in_claim_invite(request, bridge_id=self.bridge_ids[1])
        self.assertEqual(failed.exception.code, "PAIRING_COMMIT_FAILED")
        first_token = inviter._state['invites'][request['inviteId']]['nodeToken']
        self.assertNotIn(self.boards[0], self.grants[1])
        replacement = inviter.invite()
        self.assertIn(request['inviteId'], inviter._state['invites'])
        self.assertEqual(inviter.active_invites()[0]['inviteId'], replacement['inviteId'])
        response = inviter._in_claim_invite(request, bridge_id=self.bridge_ids[1])
        self.assertEqual(response["token"], first_token)
        self.assertEqual(self.commits[1][self.ids[0]]["token"], "b" * 64)
        self.assertEqual(self.grants[1][self.boards[0]]["token"], first_token)
        reloaded = self.make_node(1)
        self.assertEqual(reloaded._in_claim_invite(request, bridge_id=self.bridge_ids[1]), response)
        self.assertNotIn(self.ids[0], self.commits[0])

    def test_bidirectional_definite_refusal_revokes_prewritten_inbound(self):
        self.bridge_config(0)
        self.bridge_config(1)
        ticket = self.nodes[1].invite(direction='bidirectional')["link"]
        self.statuses[0]["configured"] = True
        self.nodes[0]._rpc = lambda bridge_id, route, method, fact: (
            self.nodes[1]._in_preview({}, bridge_id=self.bridge_ids[1]) if method == "preview"
            else (_ for _ in ()).throw(BoardError("PAIRING_INVITE_CLAIMED", "already claimed")))
        with self.assertRaises(BoardError) as refused:
            self.nodes[0].pair(ticket)
        self.assertEqual(refused.exception.code, "PAIRING_INVITE_CLAIMED")
        self.assertEqual(self.revoked[0], [self.boards[1]])
        self.assertNotIn(self.boards[1], self.grants[0])
        claim = self.nodes[0]._state["claims"][decode_link(ticket, "hmb-pair")["inviteId"]]
        self.assertEqual(claim["status"], "rejected")

    def test_transport_failure_keeps_pending_claim_and_retry_reuses_token(self):
        self.bridge_config(0)
        self.bridge_config(1)
        ticket = self.nodes[1].invite(direction='bidirectional')["link"]
        failures = {"left": 1}

        def fail(route, method, fact):
            if method == "claim_invite" and failures["left"]:
                failures["left"] -= 1
                raise BoardError("C4_UNAVAILABLE", "temporary link drop")

        self.forward(0, 1, fail=fail)
        with self.assertRaises(BoardError) as dropped:
            self.nodes[0].pair(ticket)
        self.assertEqual(dropped.exception.code, "C4_UNAVAILABLE")
        token = self.grants[0][self.boards[1]]["token"]
        self.assertEqual(self.revoked[0], [])
        claim = self.nodes[0]._state["claims"][decode_link(ticket, "hmb-pair")["inviteId"]]
        self.assertEqual((claim["status"], claim["initiatorToken"]), ("completing", token))
        self.forward(0, 1)
        result = self.nodes[0].pair(ticket)
        self.assertEqual(result["status"], "complete")
        self.assertEqual(self.commits[1][self.ids[0]]["token"], token)
        self.assertEqual(self.commits[0][self.ids[1]]["token"],
                         self.grants[1][self.boards[0]]["token"])
        self.assertEqual(self.nodes[1]._state["invites"][decode_link(ticket, "hmb-pair")["inviteId"]]
                         ["claimant"]["reverseToken"], token)

    def test_transient_relay_failure_keeps_prepared_inbound_for_retry(self):
        self.bridge_config(0)
        self.bridge_config(1)
        ticket = self.nodes[1].invite(direction='bidirectional')['link']
        self.forward(0, 1)
        grant = self.nodes[0].grant_inbound

        def interrupted(record):
            grant(record)
            raise BoardError('C4_UNAVAILABLE', 'relay temporarily unavailable')

        self.nodes[0].grant_inbound = interrupted
        with self.assertRaises(BoardError) as error:
            self.nodes[0].pair(ticket)
        self.assertEqual(error.exception.code, 'C4_UNAVAILABLE')
        token = self.grants[0][self.boards[1]]['token']
        self.assertEqual(self.revoked[0], [])
        self.nodes[0].grant_inbound = grant
        self.assertEqual(self.nodes[0].pair(ticket)['status'], 'complete')
        self.assertEqual(self.commits[1][self.ids[0]]['token'], token)

    def test_bidirectional_final_commit_deterministic_rejection_revokes_inbound(self):
        for code in ('NODE_LEDGER_MISMATCH', 'ALIAS_CONFLICT', 'INVALID_ARGUMENT'):
            with self.subTest(code=code):
                self.bridge_config(0)
                self.bridge_config(1)
                ticket = self.nodes[1].invite(direction='bidirectional')['link']
                self.forward(0, 1)
                original_commit = self.nodes[0].commit_outbound

                def reject_commit(_params, _info):
                    raise BoardError(code, 'deterministic commit rejection')

                self.nodes[0].commit_outbound = reject_commit
                try:
                    with self.assertRaises(BoardError) as error:
                        self.nodes[0].pair(ticket)
                    self.assertEqual(error.exception.code, code)
                    self.assertIn(self.boards[1], self.revoked[0])
                    claim = self.nodes[0]._state['claims'][decode_link(ticket, 'hmb-pair')['inviteId']]
                    self.assertEqual(claim['status'], 'rejected')
                finally:
                    self.nodes[0].commit_outbound = original_commit
                    self.grants[0].clear()
                    self.grants[1].clear()
                    self.commits[0].clear()
                    self.commits[1].clear()
                    self.revoked[0].clear()
                    node_credential_path(self.directory / 'node-1', self.ids[0]).unlink(missing_ok=True)
