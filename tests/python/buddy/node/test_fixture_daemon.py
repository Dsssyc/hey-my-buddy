"""Peer fixture token rotation keeps its bridge binding."""
from pathlib import Path
import tempfile
import unittest
import uuid

from buddy.node.fixture_daemon import configure_peer
from hey_my_buddy.protocol.c4_relay import read_private_json


class FixturePeerTests(unittest.TestCase):
    def test_token_rotation_preserves_existing_bridge(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            bridge_id = str(uuid.uuid4())
            params = {'stateDir': str(root), 'nodeName': 'fixture', 'boardId': str(uuid.uuid4())}
            first = configure_peer(params | {'bridgeId': bridge_id})
            second = configure_peer(params)
            grant = read_private_json(root / 'node-config.json')['boards'][params['boardId']]
            self.assertEqual(grant['bridgeId'], bridge_id)
            self.assertEqual(grant['token'], second['token'])
            self.assertNotEqual(first['token'], second['token'])
            replacement = str(uuid.uuid4())
            configure_peer(params | {'bridgeId': replacement})
            grant = read_private_json(root / 'node-config.json')['boards'][params['boardId']]
            self.assertEqual(grant['bridgeId'], replacement)
