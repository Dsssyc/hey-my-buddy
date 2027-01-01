"""The stopped single-bridge stock and its backup round-trip together."""
from contextlib import closing, contextmanager, ExitStack
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest import mock
import uuid

from blackboard.store.upgrade_fixture import load_fixture, complete_fixture_cleanup
from hey_my_buddy.blackboard.store import backup
from hey_my_buddy.blackboard.store.upgrade import STEPS, upgrade_state
from hey_my_buddy.buddy.node.daemon import NodeRuntime
from hey_my_buddy.errors import BoardError
from hey_my_buddy.install import upgrade
from hey_my_buddy.protocol.c4_relay import read_private_json, write_private_json


class MultiBridgeUpgradeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.state = Path(temporary.name) / 'state'
        load_fixture(self.state)
        with closing(sqlite3.connect(self.state / 'board.sqlite3')) as db:
            db.row_factory = sqlite3.Row
            complete_fixture_cleanup(db)
            for version in range(30, 49):
                STEPS[version](db)
            self.board_id = db.execute('SELECT board_id FROM board_identity WHERE id=1').fetchone()[0]
            self.remote_id = str(uuid.uuid4())
            db.execute("INSERT INTO execution_nodes(node_id,node_name,is_local,platform,arch,trust_state,"
                       "relay_route,created_at,updated_at) VALUES (?, 'remote-test', 0, 'linux', 'x64', 'active', ?, 't', 't')",
                       (self.remote_id, 'hmb-node-' + self.remote_id))
            db.commit()
        self.peer_board = str(uuid.uuid4())
        self.network = {'bridge': 'https://example.test', 'bridgeToken': 'token', 'clusterSecret': 'a' * 64,
                        'relayId': 'hmb-node-' + str(uuid.uuid4()), 'seeds': ['iroh://' + 'b' * 64]}
        self.node = {'nodeId': str(uuid.uuid4()), 'nodeName': 'node', 'capacity': 2,
                     'boards': {self.peer_board: {'token': 'b' * 64, 'peerNodeId': self.remote_id,
                                                 'peerNodeName': 'remote', 'pairedAt': 'now', 'state': 'active'}},
                     'boardInputs': {self.peer_board: {'route': 'hmb-board-input-' + self.peer_board}}}
        write_private_json(self.state / 'network/config.json', self.network)
        write_private_json(self.state / 'network/pairing.json', {'invites': {}, 'claims': {}})
        write_private_json(self.state / 'local-node/node-config.json', self.node)
        write_private_json(self.state / 'network/known-peers.json', {'peers': {}})
        relay = self.state / 'network/relay-state'
        relay.mkdir()
        (relay / 'identity').write_text('old identity')

    def test_upgrade_and_rollback_restore_database_and_all_files(self):
        saved = backup.create(self.state, runtime_identity=None, plugin_commit=None, contract_version='0.85.0')
        manifest = backup.verify(Path(saved['path']))
        self.assertTrue({'state/network/config.json', 'state/network/pairing.json',
                         'state/local-node/node-config.json'} <= manifest['files'].keys())
        self.assertEqual(upgrade_state(self.state)['sourceSchema'], 49)
        upgrade._migrate_single_bridge(self.state)
        bridge_id = str(uuid.uuid5(uuid.NAMESPACE_URL, f'hmb-migrated-bridge:{self.board_id}'))
        self.assertEqual(read_private_json(self.state / 'network/bridges.json'),
                         {'format': 1, 'bridges': [self.network | {'bridgeId': bridge_id}]})
        self.assertEqual((self.state / 'network/bridges' / bridge_id / 'relay-state/identity').read_text(), 'old identity')
        self.assertEqual(read_private_json(self.state / 'local-node/node-config.json')['boards'][self.peer_board]['bridgeId'], bridge_id)
        with closing(sqlite3.connect(self.state / 'board.sqlite3')) as db:
            self.assertEqual(db.execute('SELECT bridge_id FROM execution_nodes WHERE node_id=?', (self.remote_id,)).fetchone()[0], bridge_id)
        upgrade.restore(self.state, Path(saved['path']))
        upgrade._restore_node_state(self.state, 49)
        self.assertFalse((self.state / 'network/bridges.json').exists())
        self.assertFalse((self.state / 'network/bridges').exists())
        self.assertEqual(read_private_json(self.state / 'local-node/node-config.json'), self.node)
        self.assertEqual(read_private_json(self.state / 'network/config.json'), self.network)
        with closing(sqlite3.connect(self.state / 'board.sqlite3')) as db:
            self.assertEqual(db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0], '49')

    def _cutover(self, mode):
        root = self.state.parent / 'runtimes'
        previous, target = root / ('a' * 32), root / ('b' * 32)
        previous.mkdir(parents=True)
        target.mkdir()
        endpoint = {'runtimeIdentity': 'runtime:' + previous.name, 'serviceId': 'old',
                    'pid': 123, 'contractVersion': '0.85.0'}
        (self.state / 'control.json').write_text(json.dumps(endpoint))
        health = endpoint | {'runtimeContentId': previous.name, 'runtimeStable': True, 'maxConcurrent': 2}
        alive = {'previous': True, 'target': False}

        @contextmanager
        def prepared(*_args, **_kwargs):
            yield {'runtimeDir': str(target)}

        def probe(_state, runtime):
            key = 'previous' if runtime == previous else 'target'
            return health | {'runtimeContentId': runtime.name} if alive[key] else None

        def detach(_state, runtime, **_kwargs):
            alive['previous' if runtime == previous else 'target'] = False

        def start(_state, runtime):
            if runtime == target and mode == 'crash':
                raise KeyboardInterrupt('injected crash')
            alive['previous' if runtime == previous else 'target'] = True
            return health | {'runtimeContentId': runtime.name}

        def verify(_state, runtime, _health, _expected, **_kwargs):
            if runtime == target and mode == 'failure':
                raise BoardError('INJECTED_VERIFY', 'replacement rejected')
            return {'runtimeContentId': runtime.name}

        with ExitStack() as stack:
            for name, options in (
                ('runtime.runtime_root', {'return_value': root}), ('runtime.is_ready', {'return_value': True}),
                ('runtime.read_ready', {'return_value': {'sourceCommit': 'fixture'}}),
                ('_prepare_runtime', {'side_effect': prepared}), ('probe', {'side_effect': probe}),
                ('detach', {'side_effect': detach}), ('start', {'side_effect': start}),
                ('verify_started', {'side_effect': verify}), ('write_active_runtime', {}),
                ('retain_runtimes', {'return_value': {'complete': True}}),
            ):
                stack.enter_context(mock.patch('hey_my_buddy.install.upgrade.' + name, **options))
            if mode == 'verified-crash':
                finish = upgrade._finish_network_migration
                calls = 0

                def interrupt_once(*args):
                    nonlocal calls
                    calls += 1
                    if calls == 1:
                        raise KeyboardInterrupt('injected after verification')
                    return finish(*args)

                stack.enter_context(mock.patch.object(upgrade, '_finish_network_migration', side_effect=interrupt_once))
            if mode in ('crash', 'verified-crash'):
                with self.assertRaises(KeyboardInterrupt):
                    upgrade.upgrade(self.state)
                self.assertTrue((self.state / 'network/bridges.json').exists())
                return upgrade.recover(self.state, root)
            return upgrade.upgrade(self.state)

    def test_verified_cutover_uses_new_files_and_retires_old_network(self):
        result = self._cutover('success')
        self.assertTrue(result['upgraded'], result)
        self.assertTrue((self.state / 'network/bridges.json').exists())
        self.assertFalse((self.state / 'network/config.json').exists())
        self.assertFalse((self.state / 'network/relay-state').exists())
        self.assertIn('bridgeId', read_private_json(self.state / 'local-node/node-config.json')['boards'][self.peer_board])

    def _assert_rollback(self, mode):
        result = self._cutover(mode)
        self.assertFalse(result['upgraded'], result)
        self.assertEqual(read_private_json(self.state / 'local-node/node-config.json'), self.node)
        self.assertEqual(read_private_json(self.state / 'network/config.json'), self.network)
        self.assertEqual(read_private_json(self.state / 'network/pairing.json'), {'invites': {}, 'claims': {}})
        self.assertFalse((self.state / 'network/bridges.json').exists())
        self.assertFalse((self.state / 'network/bridges').exists())
        with closing(sqlite3.connect(self.state / 'board.sqlite3')) as db:
            self.assertEqual(db.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0], '49')

    def test_failed_verification_restores_old_stock(self):
        self._assert_rollback('failure')

    def test_contract_change_retires_old_pairing_records_after_backup(self):
        path = self.state / 'network/pairing.json'
        old = {'invites': {'old': {'secretHash': 'a' * 64}}, 'claims': {'pending': {'status': 'completing'}}}
        write_private_json(path, old)
        self.assertTrue(self._cutover('success')['upgraded'])
        self.assertEqual(read_private_json(path), {'invites': {}, 'claims': {}})

    def test_failed_contract_change_restores_pairing_records(self):
        path = self.state / 'network/pairing.json'
        old = {'invites': {'old': {'secretHash': 'a' * 64}}, 'claims': {'pending': {'status': 'completing'}}}
        write_private_json(path, old)
        self.assertFalse(self._cutover('failure')['upgraded'])
        self.assertEqual(read_private_json(path), old)

    def test_crash_recovery_restores_old_stock(self):
        self._assert_rollback('crash')

    def test_verified_crash_recovery_finishes_old_network_cleanup(self):
        result = self._cutover('verified-crash')
        self.assertTrue(result['upgraded'], result)
        self.assertFalse((self.state / 'network/config.json').exists())
        self.assertTrue((self.state / 'network/bridges.json').exists())

    def test_missing_old_network_does_not_invent_a_bridge(self):
        (self.state / 'network/config.json').unlink()
        legacy_board = str(uuid.uuid4())
        existing_bridge = str(uuid.uuid4())
        node = self.node | {'boards': self.node['boards'] | {
            legacy_board: {'token': 'c' * 64, 'state': 'draining-revoked'}}}
        pairing = {'invites': {'old': {'secretHash': 'old'}, 'current': {'bridgeId': existing_bridge}},
                   'claims': {'old': {'status': 'pending'}, 'current': {'bridgeId': existing_bridge}}}
        write_private_json(self.state / 'local-node/node-config.json', node)
        write_private_json(self.state / 'network/pairing.json', pairing)
        saved = backup.create(self.state, runtime_identity=None, plugin_commit=None, contract_version='0.85.0')
        upgrade_state(self.state)
        upgrade._migrate_single_bridge(self.state)
        self.assertFalse((self.state / 'network/bridges.json').exists())
        normalized = read_private_json(self.state / 'local-node/node-config.json')
        self.assertNotIn('boardInputs', normalized)
        self.assertEqual(normalized['boards'][self.peer_board], {'token': 'b' * 64, 'state': 'draining-revoked'})
        self.assertEqual(normalized['boards'][legacy_board], node['boards'][legacy_board])
        self.assertEqual(read_private_json(self.state / 'network/pairing.json'), {
            'invites': {'current': {'bridgeId': existing_bridge}},
            'claims': {'current': {'bridgeId': existing_bridge}}})
        runtime = NodeRuntime(self.state / 'local-node')
        runtime._load()
        runtime.ledger.close()
        with closing(sqlite3.connect(self.state / 'board.sqlite3')) as db:
            self.assertIsNone(db.execute('SELECT bridge_id FROM execution_nodes WHERE node_id=?', (self.remote_id,)).fetchone()[0])
        upgrade.restore(self.state, Path(saved['path']))
        upgrade._restore_node_state(self.state, 49)
        self.assertEqual(read_private_json(self.state / 'local-node/node-config.json'), node)
        self.assertEqual(read_private_json(self.state / 'network/pairing.json'), pairing)
        self.assertFalse((self.state / 'network/bridges.json').exists())

    def test_backup_restores_existing_multi_bridge_configuration(self):
        upgrade_state(self.state)
        config = {'format': 1, 'bridges': [self.network | {'bridgeId': str(uuid.uuid4())}]}
        path = self.state / 'network/bridges.json'
        write_private_json(path, config)
        saved = backup.create(self.state, runtime_identity=None, plugin_commit=None, contract_version='0.86.0')
        self.assertIn('state/network/bridges.json', backup.verify(Path(saved['path']))['files'])
        write_private_json(path, {'format': 1, 'bridges': []})
        upgrade.restore(self.state, Path(saved['path']))
        self.assertEqual(read_private_json(path), config)

    def test_cutover_cleanup_requires_an_older_changed_contract(self):
        path = self.state / 'network/bridges.json'
        write_private_json(path, {'format': 1, 'bridges': []})
        for journal in ({}, {'contractChanged': False, 'before': {'schema': 49}},
                        {'contractChanged': True}, {'contractChanged': True, 'before': {'schema': 50}}):
            with self.subTest(journal=journal):
                self.assertEqual(upgrade._finish_network_migration(self.state, journal), {})
                self.assertEqual(read_private_json(self.state / 'network/config.json'), self.network)

    @unittest.skipIf(os.name == 'nt', 'Creating symlinks on Windows requires additional privileges')
    def test_backup_refuses_linked_intermediate_directory(self):
        path = self.state / 'network'
        path.rename(self.state / 'network-original')
        path.symlink_to(self.state / 'network-original', target_is_directory=True)
        with self.assertRaises(BoardError) as error:
            backup.create(self.state, runtime_identity=None, plugin_commit=None, contract_version='0.85.0')
        self.assertEqual(error.exception.code, 'BACKUP_UNSAFE_PATH')
