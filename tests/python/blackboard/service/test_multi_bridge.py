"""Bridge supervision and all three bridge-bound admission paths."""
from pathlib import Path
from contextlib import nullcontext
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import uuid

from hey_my_buddy.blackboard.service.bridge_manager import BridgeManager
from hey_my_buddy.blackboard.service.daemon import _BoardInput
from hey_my_buddy.blackboard.service.mesh_pairing import MeshPairing
from hey_my_buddy.blackboard.service.node_pool import NodePool
from hey_my_buddy.buddy.node.daemon import NodeRuntime
from hey_my_buddy.errors import BoardError
from hey_my_buddy.json_codec import canonical_json
from hey_my_buddy.protocol.c4_relay import node_credential_path, write_private_json
from hey_my_buddy.protocol.contracts import CONTRACT_VERSION
from hey_my_buddy.protocol.mesh_link import decode_link, encode_link
from hey_my_buddy.protocol.node_control import BOARD_ID_METADATA, INPUT_BINDING_METADATA, NODE_ID_METADATA


def uid():
    return str(uuid.uuid4())


class FakeRelay:
    def __init__(self, directory, config, _register, **_kwargs):
        self.directory, self.config = directory, config
        self.stopped = False

    def start(self):
        if self.config.get('bridge') == 'https://offline.test':
            raise BoardError('C4_UNAVAILABLE', 'offline')

    def endpoint(self):
        if self.stopped:
            raise BoardError('C4_UNAVAILABLE', 'stopped')
        return {'url': 'http://127.0.0.1:1234', 'ipcRoot': str(self.directory),
                'seedUrl': 'iroh://' + 'a' * 64, 'relayId': self.config['relayId']}

    def status(self):
        return {'running': not self.stopped, 'peers': []}

    def stop(self):
        self.stopped = True


class MultiBridgeTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.node, self.board, self.peer, self.peer_board = uid(), uid(), uid(), uid()
        self.a, self.b = uid(), uid()

    def test_independent_start_and_remove_does_not_retire_other_bridge(self):
        configs = [{'bridgeId': self.a, 'relayId': 'hmb-node-' + self.node, 'bridge': 'https://offline.test'},
                   {'bridgeId': self.b, 'relayId': 'hmb-node-' + self.node, 'bridge': 'https://online.test'}]
        write_private_json(self.root / 'network/bridges.json', {'format': 1, 'bridges': configs})
        retired = []
        with patch('hey_my_buddy.blackboard.service.bridge_manager.C4RelaySupervisor', FakeRelay):
            manager = BridgeManager(self.root, node_id=self.node, board_id=self.board,
                                    register_routes=Mock(), retire_clients=retired.append,
                                    references=lambda _: {}, startup_timeout=.2)
            self.addCleanup(manager.close)
            start = time.monotonic()
            manager.start_all()
            self.assertLess(time.monotonic() - start, .2)
            deadline = time.monotonic() + 2
            while time.monotonic() < deadline:
                try:
                    endpoint = manager.endpoint(self.b)
                    break
                except BoardError:
                    time.sleep(.01)
            else:
                self.fail('healthy bridge did not start')
            self.assertTrue(endpoint['seedUrl'].startswith('iroh://'))
            self.assertIn(next(item for item in manager.status() if item['bridgeId'] == self.a)['state'],
                          ('offline', 'error'))
            manager.remove(self.a)
            self.assertEqual(retired, [self.a])
            self.assertEqual(manager.endpoint(self.b), endpoint)
            manager.close()

    def test_add_and_update_restore_configuration_when_start_fails(self):
        with patch('hey_my_buddy.blackboard.service.bridge_manager.C4RelaySupervisor', FakeRelay):
            manager = BridgeManager(self.root, node_id=self.node, board_id=self.board,
                                    register_routes=Mock(), retire_clients=Mock(), references=lambda _: {},
                                    startup_timeout=.2)
            with patch('hey_my_buddy.blackboard.service.bridge_manager.threading.Thread.start',
                       side_effect=RuntimeError('cannot start')):
                with self.assertRaisesRegex(RuntimeError, 'cannot start'):
                    manager.add({'bridge': 'https://one.test'})
            self.assertEqual(manager.configs(), [])
            bridge_id = manager.add({'bridge': 'https://one.test'})
            original = manager.config(bridge_id)
            with patch.object(manager, '_await', side_effect=BoardError('C4_UNAVAILABLE', 'injected')):
                with self.assertRaises(BoardError):
                    manager.update(bridge_id, {'bridgeToken': 'new-token'})
            self.assertEqual(manager.config(bridge_id), original)
            manager.close()

    def test_rename_persists_or_clears_label_without_restarting_relay_and_validates_request(self):
        from hey_my_buddy.protocol.c4_relay import read_private_json
        from hey_my_buddy.protocol.requests import dump_request, parse_request

        retired = []
        with patch('hey_my_buddy.blackboard.service.bridge_manager.C4RelaySupervisor', FakeRelay):
            manager = BridgeManager(self.root, node_id=self.node, board_id=self.board,
                                    register_routes=Mock(), retire_clients=retired.append,
                                    references=lambda _: {}, startup_timeout=.2)
            self.addCleanup(manager.close)
            bridge_id = manager.add({'bridge': 'https://one.test', 'bridgeToken': 'tok'})
            relay_before = manager._workers[bridge_id]['relay']

            parsed = parse_request('mesh-configure', {'action': 'rename', 'bridgeId': bridge_id, 'label': '  Singapore VPS  '},
                                   audience='operations')
            self.assertEqual(dump_request(parsed), {'action': 'rename', 'bridgeId': bridge_id, 'label': 'Singapore VPS'})
            manager.rename(bridge_id, parsed.label)
            self.assertIs(manager._workers[bridge_id]['relay'], relay_before)
            self.assertEqual(retired, [])
            self.assertEqual(manager.status()[0]['label'], 'Singapore VPS')
            saved = read_private_json(self.root / 'network/bridges.json')
            self.assertEqual(saved['bridges'][0]['label'], 'Singapore VPS')

            cleared = parse_request('mesh-configure', {'action': 'rename', 'bridgeId': bridge_id, 'label': '   '},
                                    audience='operations')
            self.assertEqual(dump_request(cleared), {'action': 'rename', 'bridgeId': bridge_id, 'label': None})
            manager.rename(bridge_id, cleared.label)
            self.assertIsNone(manager.status()[0]['label'])
            self.assertNotIn('label', read_private_json(self.root / 'network/bridges.json')['bridges'][0])

            null_clear = parse_request('mesh-configure', {'action': 'rename', 'bridgeId': bridge_id, 'label': None},
                                       audience='operations')
            self.assertEqual(dump_request(null_clear), {'action': 'rename', 'bridgeId': bridge_id, 'label': None})

            with patch.object(manager, '_save', side_effect=OSError('disk full')):
                with self.assertRaises(OSError):
                    manager.rename(bridge_id, 'Rollback Me')
            self.assertIsNone(manager.status()[0]['label'])

            with self.assertRaises(BoardError) as unknown:
                manager.rename(uid(), 'Ghost')
            self.assertEqual(unknown.exception.code, 'NOT_FOUND')

            for bad in (
                {'action': 'rename', 'label': 'No ID'},
                {'action': 'rename', 'bridgeId': bridge_id},
                {'action': 'rename', 'bridgeId': bridge_id, 'label': 'bad\nline'},
                {'action': 'rename', 'bridgeId': bridge_id, 'label': 'x' * 129},
                {'action': 'rename', 'bridgeId': bridge_id, 'label': 'ok', 'bridgeLink': 'hmb-bridge://abc'},
                {'action': 'status', 'label': 'nope'},
            ):
                with self.subTest(bad=bad), self.assertRaises(BoardError) as invalid:
                    parse_request('mesh-configure', bad, audience='operations')
                self.assertEqual(invalid.exception.code, 'INVALID_ARGUMENT')
            manager.close()

    def test_relay_start_never_holds_the_snapshot_lock(self):
        entered, release = threading.Event(), threading.Event()

        class SlowRelay(FakeRelay):
            def start(self):
                entered.set()
                if not release.wait(2):
                    raise AssertionError('test relay was not released')

        with patch('hey_my_buddy.blackboard.service.bridge_manager.C4RelaySupervisor', SlowRelay):
            manager = BridgeManager(self.root, node_id=self.node, board_id=self.board,
                                    register_routes=Mock(), retire_clients=Mock(), references=lambda _: {},
                                    startup_timeout=2)
            results = []
            thread = threading.Thread(target=lambda: results.append(manager.add({'bridge': 'https://slow.test'})))
            thread.start()
            try:
                self.assertTrue(entered.wait(1))
                self.assertTrue(manager._lock.acquire(blocking=False))
                manager._lock.release()
                self.assertEqual(len(manager.status()), 1)
            finally:
                release.set()
                thread.join(3)
                manager.close()
            self.assertFalse(thread.is_alive())
            self.assertEqual(len(results), 1)

    def test_three_admission_routes_refuse_cross_bridge(self):
        token = 'a' * 64
        node = object.__new__(NodeRuntime)
        node.local_board_id = self.board
        node.node_id = self.node
        node._configuration = lambda: {'boards': {self.peer_board: {'token': token, 'state': 'active', 'bridgeId': self.a}}}
        context = SimpleNamespace(metadata={BOARD_ID_METADATA: self.peer_board, 'token': token},
                                  target='query_attempt', call_id=None)
        self.assertTrue(node._board_admission(context, bridge_id=self.a)._allowed)
        self.assertFalse(node._board_admission(context, bridge_id=self.b)._allowed)

        write_private_json(node_credential_path(self.root, self.peer), {'token': token})
        def authorize(_fact, *, bridge_id):
            if bridge_id != self.a:
                raise BoardError('NODE_INPUT_REFUSED', 'wrong bridge')
            return self.root / 'input'
        store = SimpleNamespace(directory=self.root, authorize_node_input=authorize)
        fact = {'boardId': self.board, 'nodeId': self.peer, 'taskId': uid(), 'attemptId': uid(),
                'generation': 1, 'sha256': 'b' * 64, 'sizeBytes': 1}
        metadata = {BOARD_ID_METADATA: self.board, NODE_ID_METADATA: self.peer, 'token': token,
                    INPUT_BINDING_METADATA: canonical_json(fact)}
        self.assertTrue(_BoardInput(store, self.board, bridge_id=self.a).admit(SimpleNamespace(metadata=metadata))._allowed)
        self.assertFalse(_BoardInput(store, self.board, bridge_id=self.b).admit(SimpleNamespace(metadata=metadata))._allowed)

        bridges = SimpleNamespace(select=lambda _: self.a, config=lambda _: {'bridge': 'https://bridge.test',
                                  'bridgeToken': 'token', 'clusterSecret': 'c' * 64},
                                  status=lambda: [{'bridgeId': self.a, 'state': 'online',
                                                   'seedUrl': 'iroh://' + 'd' * 64, 'peers': []}],
                                  pin=lambda _: nullcontext())
        info = {'nodeId': self.node, 'nodeBoardId': self.board, 'nodeName': 'local', 'ledgerId': uid(),
                'platform': 'test', 'arch': 'test'}
        grants = Mock()
        peer_info = {'nodeId': self.peer, 'nodeBoardId': self.peer_board, 'nodeName': 'peer', 'ledgerId': uid(),
                     'platform': 'test', 'arch': 'test'}
        pairing = MeshPairing(self.root / 'pairing', node_id=self.node, board_id=self.board, node_name=lambda: 'local',
                              bridges=bridges, grant_inbound=grants, revoke_inbound=Mock(), list_inbound=lambda: [],
                              verify_node=Mock(return_value=peer_info), commit_outbound=Mock(),
                              upgrading=lambda: False, local_info=lambda: info, conflict=Mock())
        ticket = decode_link(pairing.invite(self.a, direction='bidirectional')['link'], 'hmb-pair')
        request = {'inviteId': ticket['inviteId'], 'inviteSecret': ticket['inviteSecret'],
                   'initiatorNodeId': self.peer, 'initiatorBoardId': self.peer_board, 'initiatorNodeName': 'peer',
                   'initiatorPlatform': 'test', 'initiatorArch': 'test', 'direction': 'bidirectional',
                   'reverseToken': 'a' * 64, 'reverseRelayRoute': f'hmb-node-{self.peer}',
                   'reverseInputRoute': f'hmb-board-input-{self.peer_board}',
                   'contractVersion': CONTRACT_VERSION}
        with self.assertRaises(BoardError) as denied:
            pairing._in_claim_invite(request, bridge_id=self.b)
        self.assertEqual(denied.exception.code, 'PAIRING_CONFLICT')
        grants.assert_not_called()
        pairing._in_claim_invite(request, bridge_id=self.a)
        self.assertEqual(grants.call_args.args[0]['bridgeId'], self.a)

    def test_publishers_unregister_only_their_own_generation(self):
        node = object.__new__(NodeRuntime)
        node._publisher_lock = threading.Lock()
        node._publishers = {}
        node.relay_route = 'hmb-node-' + self.node
        node.control = Mock()
        node.wake = Mock()
        first, second = Mock(), Mock()
        old = node.register_relay(first, bridge_id=self.a)
        new = node.register_relay(second, bridge_id=self.a)
        node.unregister_relay(self.a, old)
        self.assertEqual(set(node._publishers), {(self.a, new)})

    def test_monitor_broadcasts_to_all_current_publishers(self):
        node = object.__new__(NodeRuntime)
        node._publisher_lock = threading.Lock()
        first, second = Mock(), Mock()
        node._publishers = {(self.a, 'generation-a'): first, (self.b, 'generation-b'): second}
        node._closing, node.wake = threading.Event(), threading.Event()
        node._change, node._sequence = threading.Condition(), 0
        sequence = [1]
        node.ledger = SimpleNamespace(sequence=lambda: sequence[0], active_count=lambda: 0)
        node.supervisor = SimpleNamespace(tick=lambda: None)
        node._configuration = lambda: {'boards': {}}
        node._catalog_digest_callback, node._last_catalog_digest = None, None
        thread = threading.Thread(target=node._monitor, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 2
            while (not first.publish.called or not second.publish.called) and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertTrue(first.publish.called)
            self.assertTrue(second.publish.called)
            node.unregister_relay(self.a, 'generation-a')
            sequence[0] = 2
            node.wake.set()
            deadline = time.monotonic() + 2
            while second.publish.call_count < 2 and time.monotonic() < deadline:
                time.sleep(.01)
            self.assertEqual(first.publish.call_count, 1)
            self.assertEqual(second.publish.call_count, 2)
        finally:
            node._closing.set()
            node.wake.set()
            thread.join(2)
        self.assertFalse(thread.is_alive())

    def test_node_pool_retires_only_clients_of_the_changed_bridge(self):
        other = uid()
        rows = {self.peer: {'trust_state': 'active', 'relay_route': 'hmb-node-' + self.peer, 'bridge_id': self.a},
                other: {'trust_state': 'active', 'relay_route': 'hmb-node-' + other, 'bridge_id': self.b}}
        store = SimpleNamespace(directory=self.root, node_record=lambda node: rows[node])
        endpoints = {self.a: {'url': 'http://127.0.0.1:1', 'ipcRoot': 'a'},
                     self.b: {'url': 'http://127.0.0.1:2', 'ipcRoot': 'b'}}
        bridges = SimpleNamespace(config=lambda _: {}, endpoint=lambda bridge: endpoints[bridge])
        local = SimpleNamespace(board_id=self.board, node_id=self.node)
        for node in rows:
            write_private_json(node_credential_path(self.root, node), {'token': 'a' * 64,
                               'relayRoute': rows[node]['relay_route']})
        with patch('hey_my_buddy.blackboard.service.node_pool.NodeClient') as factory:
            factory.side_effect = lambda *_args, **_kwargs: Mock(close=Mock(return_value=True))
            pool = NodePool(store, local, bridges=bridges)
            first, second = pool.get(self.peer), pool.get(other)
            pool.retire_bridge(self.a)
            first.client.close.assert_called_once_with()
            second.client.close.assert_not_called()
            self.assertIs(pool.get(other), second)
            endpoints[self.b] = endpoints[self.b] | {'ipcRoot': 'b-new'}
            self.assertIsNot(pool.get(other), second)
            second.client.close.assert_called_once_with()
            pool.close()

    def test_fetch_input_uses_the_grant_bridge_and_derived_board_route(self):
        node = object.__new__(NodeRuntime)
        node.local_board_id = self.board
        token = 'a' * 64
        node._configuration = lambda: {'boards': {self.peer_board: {'bridgeId': self.b, 'token': token}}}
        node.relay_endpoint = Mock(return_value={'url': 'http://127.0.0.1:2', 'ipcRoot': 'bridge-b'})
        key = SimpleNamespace(board_id=self.peer_board, fact=lambda: {'boardId': self.peer_board})
        reference = {'sha256': 'b' * 64, 'sizeBytes': 1}
        with patch('hey_my_buddy.protocol.node_client.pull_board_input') as pull:
            node.fetch_input(key, reference, self.root / 'input')
        node.relay_endpoint.assert_called_once_with(self.b)
        self.assertEqual(pull.call_args.args[0], {'address': 'http://127.0.0.1:2', 'ipcRoot': 'bridge-b',
                                                  'name': 'hmb-board-input-' + self.peer_board})
        self.assertEqual(pull.call_args.args[1], token)

    def test_pull_board_input_streams_without_fixed_total_timeout_and_honors_cancel(self):
        from contextlib import nullcontext
        from hashlib import sha256
        from hey_my_buddy.protocol import node_client
        from hey_my_buddy.protocol.node_control import encode_chunk

        payload = b'0123456789' * 4
        fact = {'boardId': self.board, 'nodeId': self.node, 'taskId': 't1', 'attemptId': 'a1', 'generation': 1,
                'sha256': sha256(payload).hexdigest(), 'sizeBytes': len(payload)}
        endpoint = {'address': 'http://127.0.0.1:2', 'ipcRoot': None, 'name': 'hmb-board-input-' + self.board}

        class FakeStream:
            def __init__(self, chunks):
                self._chunks = chunks
                self.closed = False

            def __iter__(self):
                return iter(self._chunks)

            def close(self, timeout=2):
                self.closed = True

        stream = FakeStream([encode_chunk(0, payload[:20]), encode_chunk(1, payload[20:])])
        client = Mock()
        client.pull_input.return_value = stream
        runtime = Mock()
        runtime.connect.return_value = Mock()
        destination = self.root / 'pulled-input.tar'
        with (patch.object(node_client.cc, 'Runtime', return_value=runtime),
              patch.object(node_client.cc, 'close'),
              patch.object(node_client.cc, 'with_call_options', return_value=nullcontext(client)) as options):
            node_client.pull_board_input(endpoint, 'a' * 64, fact, destination)
        self.assertAlmostEqual(
            options.call_args.kwargs['timeout'],
            node_client.stream_transfer_timeout(len(payload)),
        )
        self.assertGreater(node_client.stream_transfer_timeout(112 * 1024 * 1024), 900.0)
        self.assertEqual(destination.read_bytes(), payload)
        self.assertTrue(stream.closed)

        # Cancellation aborts mid-stream without leaving staging files behind.
        aborted = [False]

        def chunk_iter():
            yield encode_chunk(0, payload[:20])
            aborted[0] = True
            yield encode_chunk(1, payload[20:])

        cancel_stream = FakeStream(chunk_iter())
        client.pull_input.return_value = cancel_stream
        cancel_dest = self.root / 'cancelled-input.tar'
        with (patch.object(node_client.cc, 'Runtime', return_value=runtime),
              patch.object(node_client.cc, 'close'),
              patch.object(node_client.cc, 'with_call_options', return_value=nullcontext(client))):
            with self.assertRaises(BoardError) as error:
                node_client.pull_board_input(endpoint, 'a' * 64, fact, cancel_dest, cancelled=lambda: aborted[0])
        self.assertEqual(error.exception.code, 'NODE_INPUT_CANCELLED')
        self.assertFalse(cancel_dest.exists())
        self.assertEqual(list(self.root.glob('.node-stream-*')), [])
        self.assertTrue(cancel_stream.closed)

    def test_mesh_matching_conflict_precedes_add_and_in_use_blocks_remove(self):
        references = {}
        with patch('hey_my_buddy.blackboard.service.bridge_manager.C4RelaySupervisor', FakeRelay):
            manager = BridgeManager(self.root, node_id=self.node, board_id=self.board,
                                    register_routes=Mock(), retire_clients=Mock(),
                                    references=lambda bridge: references.get(bridge, {}), startup_timeout=.2)
            network = {'bridge': 'https://one.test', 'bridgeToken': 'token', 'clusterSecret': 'c' * 64,
                       'seeds': ['iroh://' + 'a' * 64]}
            bridge_id = manager.add(network)
            conflict = Mock()
            pairing = MeshPairing(self.root, node_id=self.node, board_id=self.board, node_name=lambda: 'local',
                                  bridges=manager, grant_inbound=Mock(), revoke_inbound=Mock(), list_inbound=lambda: [],
                                  verify_node=Mock(), commit_outbound=Mock(),
                                  upgrading=lambda: False, local_info=Mock(), conflict=conflict)
            invitation = {'nodeId': self.peer, 'boardId': self.peer_board,
                          'mesh': {'v': 1, **network, 'seeds': ['iroh://' + 'b' * 64]}}
            self.assertEqual(pairing._join_mesh(invitation), (bridge_id, False))
            self.assertEqual(len(manager.config(bridge_id)['seeds']), 2)
            with self.assertRaises(BoardError) as mismatch:
                pairing._join_mesh(invitation | {'mesh': invitation['mesh'] | {'bridgeToken': 'other'}})
            self.assertEqual(mismatch.exception.code, 'BRIDGE_TOKEN_MISMATCH')
            other = invitation | {'mesh': invitation['mesh'] | {'bridge': 'https://two.test'}}
            conflict.side_effect = BoardError('PAIRING_CONFLICT', 'already paired')
            with self.assertRaises(BoardError) as denied:
                pairing._join_mesh(other)
            self.assertEqual(denied.exception.code, 'PAIRING_CONFLICT')
            self.assertEqual(len(manager.configs()), 1)
            conflict.side_effect = None
            new_id, created = pairing._join_mesh(other)
            self.assertTrue(created)
            self.assertNotEqual(new_id, bridge_id)
            with manager.pin(new_id):
                with self.assertRaises(BoardError) as in_flight:
                    manager.remove(new_id)
                self.assertEqual(in_flight.exception.code, 'BRIDGE_IN_USE')
            references[bridge_id] = {'outbound': [{'nodeId': self.peer}]}
            with self.assertRaises(BoardError) as in_use:
                manager.remove(bridge_id)
            self.assertEqual(in_use.exception.code, 'BRIDGE_IN_USE')
            manager.close()

    def test_two_bridges_pair_distinct_peers_without_restarting_the_first(self):
        ids = [uid(), uid(), uid()]
        boards = [uid(), uid(), uid()]
        ledgers = [uid(), uid(), uid()]
        networks = [{'bridge': f'https://bridge-{i}.test', 'bridgeToken': f'token-{i}',
                     'clusterSecret': str(i) * 64, 'seeds': ['iroh://' + str(i) * 64]} for i in (1, 2)]
        managers, meshes, grants, commits, bridge_ids = [], [], [{}, {}, {}], [{}, {}, {}], []
        with patch('hey_my_buddy.blackboard.service.bridge_manager.C4RelaySupervisor', FakeRelay):
            for i in range(3):
                manager = BridgeManager(self.root / str(i), node_id=ids[i], board_id=boards[i],
                                        register_routes=Mock(), retire_clients=Mock(), references=lambda _: {},
                                        startup_timeout=.2)
                managers.append(manager)
            bridge_ids.append([managers[0].add(networks[0]), managers[0].add(networks[1])])
            bridge_ids.append([managers[1].add(networks[0])])
            bridge_ids.append([managers[2].add(networks[1])])
            first_relay = managers[0]._workers[bridge_ids[0][0]]['relay']
            info = [{'nodeId': ids[i], 'nodeBoardId': boards[i], 'nodeName': f'node-{i}',
                     'ledgerId': ledgers[i], 'platform': 'test', 'arch': 'test'} for i in range(3)]
            for i in range(3):
                def verify(node_id, token, expected_board, _bridge, i=i):
                    peer = ids.index(node_id)
                    self.assertEqual(expected_board, boards[peer])
                    self.assertEqual(grants[peer][boards[i]]['token'], token)
                    return info[peer]

                def grant(record, i=i):
                    grants[i][record['boardId']] = dict(record)

                def commit(params, _info, i=i):
                    commits[i][params['nodeId']] = dict(params)

                meshes.append(MeshPairing(self.root / str(i), node_id=ids[i], board_id=boards[i],
                                          node_name=lambda i=i: f'node-{i}', bridges=managers[i],
                                          grant_inbound=grant, revoke_inbound=lambda board, i=i: grants[i].pop(board, None),
                                          list_inbound=lambda i=i: list(grants[i].values()), verify_node=verify, commit_outbound=commit,
                                          upgrading=lambda: False, local_info=lambda i=i: info[i], conflict=Mock()))

            def rpc(local, bridge_id, route, method, fact):
                remote = ids.index(route.removeprefix('hmb-pair-'))
                local_config = managers[local].config(bridge_id)
                remote_id = next(c['bridgeId'] for c in managers[remote].configs()
                                 if c.get('bridge') == local_config.get('bridge')
                                 and c.get('clusterSecret') == local_config.get('clusterSecret'))
                return getattr(meshes[remote], '_in_' + method)(fact, bridge_id=remote_id)

            for i in range(3):
                meshes[i]._rpc = lambda bridge_id, route, method, fact, i=i: rpc(i, bridge_id, route, method, fact)
            first = meshes[1].invite(direction='bidirectional')['link']
            second = meshes[2].invite(direction='bidirectional')['link']
            self.assertEqual(meshes[0].pair(first)['status'], 'complete')
            self.assertEqual(meshes[0].pair(second)['status'], 'complete')
            self.assertEqual(commits[0][ids[1]]['bridgeId'], bridge_ids[0][0])
            self.assertEqual(commits[0][ids[2]]['bridgeId'], bridge_ids[0][1])
            self.assertIs(managers[0]._workers[bridge_ids[0][0]]['relay'], first_relay)
            for manager in managers:
                manager.close()

    def test_concurrent_cross_bridge_pairing_never_starts_a_second_relay(self):
        entered, release = threading.Event(), threading.Event()
        committed = {}
        peer_info = {'nodeId': self.peer, 'boardId': self.peer_board, 'nodeName': 'peer',
                     'relayRoute': 'hmb-node-' + self.peer, 'platform': 'test', 'arch': 'test',
                     'contractVersion': CONTRACT_VERSION}
        node_info = {'nodeId': self.peer, 'nodeBoardId': self.peer_board, 'nodeName': 'peer',
                     'relayRoute': 'hmb-node-' + self.peer, 'ledgerId': uid(), 'platform': 'test', 'arch': 'test'}
        with patch('hey_my_buddy.blackboard.service.bridge_manager.C4RelaySupervisor', FakeRelay):
            manager = BridgeManager(self.root, node_id=self.node, board_id=self.board,
                                    register_routes=Mock(), retire_clients=Mock(), references=lambda _: {},
                                    startup_timeout=.2)

            def conflict(node_id, _board_id, bridge_id):
                if node_id in committed and committed[node_id]['bridgeId'] != bridge_id:
                    raise BoardError('PAIRING_CONFLICT', 'already paired elsewhere')

            def commit(params, _info):
                committed[params['nodeId']] = params

            pairing = MeshPairing(self.root, node_id=self.node, board_id=self.board, node_name=lambda: 'local',
                                  bridges=manager, grant_inbound=Mock(), revoke_inbound=Mock(), list_inbound=lambda: [],
                                  verify_node=lambda *_: node_info,
                                  commit_outbound=commit, upgrading=lambda: False, local_info=Mock(), conflict=conflict)

            def rpc(_bridge_id, _route, method, _fact):
                if method == 'preview':
                    entered.set()
                    self.assertTrue(release.wait(2))
                    return peer_info
                return {'nodeBoardId': self.peer_board, 'relayRoute': 'hmb-node-' + self.peer, 'token': 'a' * 64}

            pairing._rpc = rpc
            def ticket(bridge):
                return encode_link('hmb-pair', {'v': 1, 'nodeId': self.peer, 'boardId': self.peer_board,
                                   'nodeName': 'peer', 'pairRoute': 'hmb-pair-' + self.peer,
                                   'seedUrl': 'iroh://' + 'a' * 64, 'inviteId': uid(), 'inviteSecret': 'b' * 64,
                                   'direction': 'bidirectional',
                                   'mesh': {'v': 1, 'bridge': bridge, 'bridgeToken': 'token',
                                            'clusterSecret': 'c' * 64, 'seeds': ['iroh://' + 'a' * 64]}})

            results = []
            def redeem(link):
                try:
                    results.append(pairing.pair(link)['status'])
                except BoardError as error:
                    results.append(error.code)

            first = threading.Thread(target=redeem, args=(ticket('https://one.test'),))
            second = threading.Thread(target=redeem, args=(ticket('https://two.test'),))
            first.start()
            try:
                self.assertTrue(entered.wait(1))
                second.start()
                time.sleep(.05)
                self.assertEqual(len(manager.configs()), 1)
            finally:
                release.set()
                first.join(3)
                if second.ident is not None:
                    second.join(3)
                manager.close()
            self.assertEqual(sorted(results), ['PAIRING_CONFLICT', 'complete'])
            self.assertEqual(len(manager.configs()), 1)
