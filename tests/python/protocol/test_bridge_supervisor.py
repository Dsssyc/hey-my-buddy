"""Bridge ownership, pin publication and token rotation without a board."""
from contextlib import ExitStack
import hashlib
import signal
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from hey_my_buddy.errors import BoardError
from hey_my_buddy.protocol import bridge_supervisor as module
from hey_my_buddy.protocol.c4_relay import read_private_json
from hey_my_buddy.protocol.mesh_link import decode_link
from protocol.test_c4_relay import test_binary
from support import BoardTestCase


class BridgeSupervisorTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name) / 'state'
        self.state.mkdir()
        self.supervisor = module.BridgeSupervisor(self.state)
        self.alive = False
        self.spawns = 0
        self.change_certificate_once = False
        self.next_token = None
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(module, 'resolve_c4_binary', return_value='c4'))
        stack.enter_context(patch.object(module.process_identity, 'boot_id', return_value='linux:00000000-0000-0000-0000-000000000001'))
        stack.enter_context(patch.object(module, 'process_start', return_value=123))
        if module.os.name != 'nt':
            stack.enter_context(patch.object(module.os, 'getsid', return_value=4321))
        stack.enter_context(patch.object(module, '_status', side_effect=lambda _: 'alive' if self.alive else 'identity-absent'))
        stack.enter_context(patch.object(module, '_stop', side_effect=self.stop_child))
        stack.enter_context(patch.object(module.subprocess, 'Popen', side_effect=self.spawn))

    def stop_child(self, _identity):
        self.alive = False
        return 'orphan-stopped'

    def spawn(self, *_args, **_kwargs):
        self.spawns += 1
        self.alive = True
        root = self.supervisor.state
        root.mkdir(exist_ok=True)
        changed = self.change_certificate_once
        self.change_certificate_once = False
        pem = ('-----BEGIN CERTIFICATE-----\nBQYHCA==\n-----END CERTIFICATE-----\n' if changed else
               '-----BEGIN CERTIFICATE-----\nAQIDBA==\n-----END CERTIFICATE-----\n')
        (root / 'bridge-cert.pem').write_text(pem)
        if not (root / 'bridge-key.pem').exists():
            (root / 'bridge-key.pem').write_text('fixture key')
        if not (root / 'bridge-token').exists():
            (root / 'bridge-token').write_text(self.next_token or f'token-{self.spawns}')
            self.next_token = None
        pin = hashlib.sha256(b'\x05\x06\x07\x08' if changed else b'\x01\x02\x03\x04').hexdigest()
        self.supervisor.log.write_text('C-Two bridge HTTPS bound to 127.0.0.1:12001\n'
                                       'C-Two bridge QUIC address discovery bound to 127.0.0.1:12002\n'
                                       f"--bridge 'https://localhost:12001?pin={pin}&quic=12002'\n")
        child = Mock(pid=4321)
        child.poll.return_value = None
        return child

    def test_start_status_stop_and_lock_are_board_independent(self):
        result = self.supervisor.start({'publicHost': 'bridge.example', 'bind': '127.0.0.1:0',
                                        'quicBind': '127.0.0.1:0', 'label': 'home'})
        fact = decode_link(result['bridgeLink'], 'hmb-bridge')
        self.assertEqual(fact['bridgeToken'], 'token-1')
        self.assertIn(':12001?pin=', fact['bridge'])
        self.assertTrue(fact['bridge'].endswith('&quic=12002'))
        self.assertEqual(self.supervisor.status()['state'], 'online')
        self.assertFalse((self.state / 'board.sqlite3').exists())
        record = read_private_json(self.supervisor.path)
        self.assertEqual(record['identity']['pid'], 4321)
        with self.supervisor.locked(), self.assertRaises(BoardError) as busy:
            self.supervisor.status()
        self.assertEqual(busy.exception.code, 'BRIDGE_BUSY')
        self.assertEqual(self.supervisor.stop()['state'], 'stopped')

    def test_unknown_identity_prevents_replacement_and_token_deletion(self):
        self.supervisor.start({'publicHost': 'bridge.example'})
        with patch.object(module, '_status', return_value='unknown'):
            for action in (lambda: self.supervisor.start({'publicHost': 'bridge.example'}), self.supervisor.stop):
                with self.assertRaises(BoardError) as error:
                    action()
                self.assertEqual(error.exception.code, 'BRIDGE_STOP_UNCONFIRMED')
        self.assertTrue((self.supervisor.state / 'bridge-token').exists())
        self.assertTrue(self.supervisor.path.exists())
        self.assertEqual(self.spawns, 1)

    def test_failed_identity_capture_leaves_a_fence_against_restart(self):
        with patch.object(module, 'process_start', side_effect=OSError('unobservable')):
            with self.assertRaises(OSError):
                self.supervisor.start({'publicHost': 'bridge.example'})
        self.assertEqual(self.supervisor.status()['state'], 'unknown')
        with self.assertRaises(BoardError) as stopped:
            self.supervisor.stop()
        self.assertEqual(stopped.exception.code, 'BRIDGE_STOP_UNCONFIRMED')
        with self.assertRaises(BoardError) as restarted:
            self.supervisor.start({'publicHost': 'bridge.example'})
        self.assertEqual(restarted.exception.code, 'BRIDGE_STOP_UNCONFIRMED')

    def test_rotation_keeps_pin_and_failure_restores_old_token(self):
        first = self.supervisor.start({'publicHost': 'bridge.example'})
        rotated = self.supervisor.rotate_token()
        self.assertEqual(rotated['pin'], first['pin'])
        self.assertNotEqual(decode_link(rotated['bridgeLink'], 'hmb-bridge')['bridgeToken'], 'token-1')
        old_token = (self.supervisor.state / 'bridge-token').read_text()
        real_start = self.supervisor._start
        called = 0

        def failing_start(config):
            nonlocal called
            called += 1
            if called == 1:
                raise BoardError('BRIDGE_START_FAILED', 'injected')
            return real_start(config)

        with patch.object(self.supervisor, '_start', side_effect=failing_start):
            with self.assertRaises(BoardError) as error:
                self.supervisor.rotate_token()
        self.assertEqual(error.exception.code, 'BRIDGE_ROTATION_FAILED')
        self.assertEqual((self.supervisor.state / 'bridge-token').read_text(), old_token)
        self.assertEqual(self.supervisor.status()['pin'], first['pin'])

    def test_foreground_reports_ready_then_stops_on_signal(self):
        supervisor = Mock()
        supervisor.start.return_value = {'state': 'online', 'bridgeLink': 'fixture'}
        handlers = {}
        order = []

        def install_handler(sig, handler):
            if callable(handler):
                handlers[sig] = handler
            return signal.SIG_DFL

        def poll():
            handlers[signal.SIGTERM](signal.SIGTERM, None)
            return None

        supervisor.child.poll.side_effect = poll
        supervisor.stop.side_effect = lambda: order.append('stop')
        with patch.object(module, 'BridgeSupervisor', return_value=supervisor), \
                patch.object(module.signal, 'signal', side_effect=install_handler):
            result = module.run({'action': 'start', 'publicHost': 'bridge.example', 'foreground': True},
                                state_dir=self.state, on_ready=lambda _: order.append('ready'))
        self.assertEqual(result['state'], 'online')
        self.assertEqual(order, ['ready', 'stop'])

    def test_rotation_restores_old_certificate_and_token_if_pin_changes(self):
        before = self.supervisor.start({'publicHost': 'bridge.example'})
        old_token = (self.supervisor.state / 'bridge-token').read_text()
        old_cert = (self.supervisor.state / 'bridge-cert.pem').read_bytes()
        self.change_certificate_once = True
        with self.assertRaises(BoardError) as error:
            self.supervisor.rotate_token()
        self.assertEqual(error.exception.code, 'BRIDGE_ROTATION_FAILED')
        self.assertEqual((self.supervisor.state / 'bridge-token').read_text(), old_token)
        self.assertEqual((self.supervisor.state / 'bridge-cert.pem').read_bytes(), old_cert)
        self.assertEqual(self.supervisor.status()['pin'], before['pin'])

    def test_rotation_refuses_an_unchanged_token(self):
        before = self.supervisor.start({'publicHost': 'bridge.example'})
        self.next_token = decode_link(before['bridgeLink'], 'hmb-bridge')['bridgeToken']
        with self.assertRaises(BoardError) as error:
            self.supervisor.rotate_token()
        self.assertEqual(error.exception.code, 'BRIDGE_ROTATION_FAILED')
        self.assertEqual(decode_link(self.supervisor.status()['bridgeLink'], 'hmb-bridge')['bridgeToken'], 'token-1')


class RealBridgeSupervisorTests(BoardTestCase):
    def test_real_bridge_start_rotate_and_stop(self):
        test_binary(self)
        supervisor = module.BridgeSupervisor(self.directory)
        try:
            started = supervisor.start({'publicHost': '127.0.0.1', 'bind': '127.0.0.1:0',
                                        'quicBind': '127.0.0.1:0'})
            fact = decode_link(started['bridgeLink'], 'hmb-bridge')
            self.assertEqual(supervisor.status()['state'], 'online')
            self.assertIn('?pin=' + started['pin'], fact['bridge'])
            rotated = supervisor.rotate_token()
            updated = decode_link(rotated['bridgeLink'], 'hmb-bridge')
            self.assertEqual(rotated['pin'], started['pin'])
            self.assertIn('?pin=' + started['pin'], updated['bridge'])
            self.assertNotEqual(updated['bridgeToken'], fact['bridgeToken'])
            self.assertEqual(supervisor.status()['state'], 'online')
            self.assertFalse((self.directory / 'board.sqlite3').exists())
        finally:
            stopped = supervisor.stop()
        self.assertEqual(stopped['state'], 'stopped')
        self.assertEqual(supervisor.status()['state'], 'stopped')
