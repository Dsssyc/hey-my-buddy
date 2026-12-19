"""The console preserves bridge conflicts as HTTP conflicts."""
import json
from unittest import mock

from console.test_console import ConsoleTestCase
from hey_my_buddy.errors import BoardError


class ConsoleBridgeErrorTests(ConsoleTestCase):
    def test_bridge_and_pairing_conflicts_return_http_409(self):
        board = self.board()
        _, browser = self.open_console(board)
        csrf = browser.bootstrap()['csrfToken']
        board.service.network = mock.Mock()
        cases = (
            ('BRIDGE_ALREADY_EXISTS', board.service.network.configure_network,
             'mesh_configure', {'action': 'add', 'network': {'seeds': ['iroh://' + 'a' * 64]}}),
            ('PAIRING_CONFLICT', board.service.network.mesh.pair, 'mesh_pair', {'target': 'fixture'}),
        )
        for code, target, operation, params in cases:
            with self.subTest(code=code):
                target.side_effect = BoardError(code, 'conflict')
                status, _, body = browser.command(operation, params, csrf=csrf)
                self.assertEqual(status, 409, body)
                self.assertEqual(json.loads(body)['error']['code'], code)
