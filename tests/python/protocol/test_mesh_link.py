"""Mesh links have one canonical wire representation."""
import base64
import json
import unittest

from hey_my_buddy.protocol.mesh_link import decode_link, encode_link


def wire(scheme, raw):
    return f"{scheme}://" + base64.urlsafe_b64encode(raw).decode().rstrip("=")


class MeshLinkTests(unittest.TestCase):
    def test_bridge_round_trip_and_fields(self):
        fact = {"v": 1, "bridge": "https://bridge.example:9443?pin=abc&quic=9444",
                "bridgeToken": "secret", "label": "香港"}
        self.assertEqual(decode_link(encode_link("hmb-bridge", fact), "hmb-bridge"), fact)
        for change in ({"label": "x\x7f"}, {"label": "中" * 43}, {"bridge": "http://example"},
                       {"bridge": "https://user:pass@example"}, {"clusterSecret": "private"}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                encode_link("hmb-bridge", {**fact, **change})

    def test_both_links_reject_noncanonical_json(self):
        invite = {"v": 1, "nodeId": "00000000-0000-0000-0000-000000000001", "nodeName": "node",
                  "boardId": "00000000-0000-0000-0000-000000000003",
                  "pairRoute": "hmb-pair-00000000-0000-0000-0000-000000000001", "seedUrl": "iroh://" + "a" * 64,
                  "inviteId": "00000000-0000-0000-0000-000000000002", "inviteSecret": "b" * 64, "direction": "one-way"}
        bridge = {"v": 1, "bridge": "https://example.test", "bridgeToken": "secret"}
        for invalid in ({key: value for key, value in invite.items() if key != 'direction'},
                        invite | {'direction': 'sideways'}, invite | {'direction': True}):
            with self.assertRaises(ValueError):
                encode_link('hmb-pair', invalid)
        for scheme, fact in (("hmb-pair", invite), ("hmb-bridge", bridge)):
            with self.subTest(scheme=scheme):
                self.assertEqual(decode_link(encode_link(scheme, fact), scheme), fact)
                for raw in (json.dumps(fact).encode(), json.dumps(fact, indent=2).encode()):
                    with self.assertRaises(ValueError):
                        decode_link(wire(scheme, raw), scheme)

    def test_invitation_mesh_rejects_non_https_bridge(self):
        fact = {"v": 1, "nodeId": "00000000-0000-0000-0000-000000000001",
                "boardId": "00000000-0000-0000-0000-000000000002", "nodeName": "node",
                "pairRoute": "hmb-pair-00000000-0000-0000-0000-000000000001", "seedUrl": "iroh://" + "a" * 64,
                "inviteId": "00000000-0000-0000-0000-000000000003", "inviteSecret": "b" * 64, "direction": "one-way",
                "mesh": {"v": 1, "bridge": "http://unsafe.example", "bridgeToken": "token",
                         "clusterSecret": "c" * 64, "seeds": ["iroh://" + "a" * 64]}}
        with self.assertRaises(ValueError):
            encode_link('hmb-pair', fact)
