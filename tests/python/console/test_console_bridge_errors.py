"""The console preserves bridge conflicts as HTTP conflicts."""
import json
from unittest import mock

from console.test_console import ConsoleTestCase
from hey_my_buddy.errors import BoardError


class ConsoleBridgeErrorTests(ConsoleTestCase):
    def test_console_link_creation_and_revocation_use_validated_operations(self):
        board = self.board()
        _, browser = self.open_console(board)
        csrf = browser.bootstrap()['csrfToken']
        board.service.network = mock.Mock()
        invite_id = '00000000-0000-4000-8000-000000000001'
        board.service.network.mesh.invite.return_value = {'inviteId': invite_id, 'link': 'fixture'}
        board.service.network.mesh.revoke_invite.return_value = {'inviteId': invite_id, 'revoked': True}
        status, _, body = browser.command('mesh_invite', {'direction': 'bidirectional'}, csrf=csrf)
        self.assertEqual(status, 200, body)
        board.service.network.mesh.invite.assert_called_once_with(None, 'bidirectional')
        status, _, body = browser.command('mesh_invite_revoke', {'inviteId': invite_id}, csrf=csrf)
        self.assertEqual(status, 200, body)
        self.assertTrue(json.loads(body)['result']['revoked'])
        board.service.network.mesh.revoke_invite.assert_called_once_with(invite_id)
        status, _, _ = browser.command('mesh_pair', {'target': 'fixture', 'bidirectional': True}, csrf=csrf)
        self.assertEqual(status, 400)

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
