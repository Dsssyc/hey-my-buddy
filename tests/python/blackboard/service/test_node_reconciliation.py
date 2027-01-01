"""Dispatch, reverse input, and result fences without a shared node filesystem."""
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import sys
import tarfile
from types import SimpleNamespace
from unittest.mock import Mock, patch
import uuid

import c_two as cc
from c_two.error import AdmissionDenied, ResourceNotFound

from hey_my_buddy.blackboard.service.daemon import _BoardInput
from hey_my_buddy.blackboard.service.execution_scheduler import ExecutionScheduler
from hey_my_buddy.blackboard.store.db import board_id
from hey_my_buddy.errors import BoardError
from hey_my_buddy.json_codec import canonical_json
from hey_my_buddy.protocol.execution import RECEIPT
from hey_my_buddy.protocol.node_control import (
    BOARD_ID_METADATA, INPUT_BINDING_METADATA, NODE_ID_METADATA,
    BoardInput, decode_chunk, encode_envelope,
)
from support import BoardTestCase


LEDGER_ID = '00000000-0000-4000-8000-000000000038'


class NodeReconciliationTests(BoardTestCase):
    def setUp(self):
        super().setUp()
        self.board_fixture = self.board()
        self.store = self.board_fixture.store
        task = self.board_fixture.submit_execution(
            requestId='node-reconciliation', task='test', adapter='command',
            cwd=str(self.workdir()), argv=[sys.executable, '-c', 'pass'], expectedSeconds=30,
        )['task']
        self.task_id = task['runId']
        claim = self.store.admit_execution(task_id=self.task_id)['claim']['attempt']
        self.attempt_id = claim['attemptId']
        self.node_id = claim['nodeId']
        with self.store.db.read() as connection:
            identity = board_id(connection)
        self.store.bind_node_ledger(self.node_id, LEDGER_ID)
        self.client = Mock()
        node = SimpleNamespace(is_local=True, board_id=identity, node_id=self.node_id, client=self.client,
                               binding={'boardId': identity, 'nodeId': self.node_id})
        self.scheduler = ExecutionScheduler(self.board_fixture.service, node,
                                            live_registry=self.board_fixture.live_registry)
        self.binding = self.scheduler._binding(self.row())

    def row(self):
        return self.store.dispatch_snapshots(self.node_id)[0]

    def lose_dispatch_reply(self):
        def lose_reply(fact, *, suffix, on_sending):
            self.assertTrue(on_sending())
            raise BoardError('ACK_LOST', 'Response was lost')

        def accept(fact, *, suffix, on_sending):
            return {'status': 'accepted'} if on_sending() else None

        self.client.dispatch_attempt.side_effect = lose_reply
        with self.assertRaisesRegex(BoardError, 'Response was lost'):
            self.scheduler._observe(self.row())
        self.first_dispatch = self.client.dispatch_attempt.call_args.args[0]
        self.assertEqual(self.row()['dispatch_state'], 'inflight-unknown')
        self.client.dispatch_attempt.reset_mock()
        self.client.dispatch_attempt.side_effect = accept

    def test_pre_send_failure_leaves_dispatch_pending(self):
        self.scheduler.node.is_local = False
        self.scheduler._next_node_info = float('inf')
        self.client.dispatch_attempt.side_effect = ResourceNotFound('Remote node is offline')
        self.scheduler._reconcile()
        row = self.row()
        self.assertEqual((row['dispatch_state'], row['execution_state'], row['current_call_id']),
                         ('pending-unstarted', 'starting', None))
        self.client.query_attempt.assert_not_called()

    def test_transient_connection_issues_preserve_the_transport_error_until_recovery(self):
        for stage in ('node-reconciliation', 'node-stop', 'reconnection:remote', 'catalog-sync:remote',
                      'node-stop:remote'):
            with self.subTest(stage=stage):
                if stage in ('node-reconciliation', 'node-stop'):
                    record = lambda error: self.store.record_execution_issue(self.attempt_id, stage, error)
                    clear = lambda: self.store.clear_execution_issue(self.attempt_id, stage)
                    kind = 'execution.issue'
                else:
                    record = lambda error: self.store.record_service_issue(stage, error)
                    clear = lambda: self.store.clear_service_issue(stage)
                    kind = 'service.issue'
                record(ResourceNotFound('Remote node is offline'))
                for code in ('NODE_RECONNECT_BACKOFF', 'NODE_CONNECT_PENDING') * 3:
                    record(BoardError(code, 'Waiting for a connection'))
                record(BoardError('C4_UNAVAILABLE', 'Remote route was removed'))
                clear()
                record(BoardError('NODE_CONNECT_PENDING', 'Opening a new connection'))
                with self.store.db.read() as connection:
                    events = connection.execute(
                        "SELECT kind,json_extract(payload_json,'$.code')"
                        " FROM events WHERE kind LIKE ? AND json_extract(payload_json,'$.stage')=? ORDER BY seq",
                        (kind + '%', stage),
                    ).fetchall()
                self.assertEqual([tuple(event) for event in events], [
                    (kind, 'ResourceNotFound'),
                    (kind + '_updated', 'C4_UNAVAILABLE'),
                    (kind + '_resolved', None),
                    (kind, 'NODE_CONNECT_PENDING'),
                ])

    def test_force_only_releases_unsent_attempt_and_resolves_node_issues(self):
        for stage in ('node-stop', 'node-reconciliation'):
            self.store.record_execution_issue(self.attempt_id, stage, ResourceNotFound('Node is offline'))
        with self.store.db.write() as connection:
            connection.execute("UPDATE attempts SET force_requested_at=?,force_reason='forced-stop' WHERE attempt_id=?",
                               (self.store.now(), self.attempt_id))
        self.scheduler._reconcile()
        self.assertEqual(self.store.task_get({'runId': self.task_id})['task']['state'], 'cancelled')
        self.client.call.assert_not_called()
        self.client.dispatch_attempt.assert_not_called()
        self.store.record_execution_issue(self.attempt_id, 'node-stop', ResourceNotFound('Late stop reply'))
        self.store.record_execution_issue(self.attempt_id, 'credential-cleanup', OSError('Retained cleanup error'))
        with self.store.db.read() as connection:
            self.assertEqual([row['stage'] for row in connection.execute(
                'SELECT stage FROM execution_issues WHERE attempt_id=?', (self.attempt_id,))], ['credential-cleanup'])
            self.assertEqual([row[0] for row in connection.execute(
                "SELECT json_extract(payload_json,'$.stage') FROM events WHERE kind='execution.issue_resolved'"
                " AND attempt_id=? ORDER BY seq", (self.attempt_id,))], ['node-stop', 'node-reconciliation'])

    def test_unknown_after_lost_ack_requires_the_original_ledger_before_retry_or_cancel(self):
        self.lose_dispatch_reply()
        for cancellation in (False, True):
            if cancellation:
                self.store.task_cancel({'runId': self.task_id, 'note': 'cancel after lost reply'})
            for ledger_fields in ({}, {'ledgerId': str(uuid.uuid4())}):
                with self.subTest(cancellation=cancellation, ledger=ledger_fields):
                    self.client.query_attempt.return_value = self.binding | {
                        'status': 'unknown', 'stopped': False, **ledger_fields}
                    with self.assertRaises(BoardError) as refused:
                        self.scheduler._observe(self.row())
                    self.assertEqual(refused.exception.code, 'NODE_LEDGER_MISMATCH')
                    self.assertEqual(self.row()['dispatch_state'], 'inflight-unknown')
                    self.assertEqual(self.row()['shutdown_confirmed'], 0)
                    self.client.call.assert_not_called()
                    self.client.dispatch_attempt.assert_not_called()
        self.client.query_attempt.return_value['ledgerId'] = LEDGER_ID
        self.client.call.return_value = {
            'ledgerId': LEDGER_ID, 'accepted': True, 'status': 'tombstoned', 'stopped': True,
            'stopReason': 'tombstoned', 'tombstoned': True,
        }
        self.scheduler._observe(self.row())
        self.assertEqual([call.args[0] for call in self.client.call.call_args_list],
                         ['cancel_attempt', 'cleanup_archive'])
        self.assertEqual(self.client.call.call_args_list[0].args[1]['ledgerId'], LEDGER_ID)
        self.assertEqual(self.client.call.call_args_list[1].args[1], self.binding)
        self.assertEqual(self.store.task_get({'runId': self.task_id})['task']['state'], 'cancelled')

    def test_unknown_after_lost_ack_replays_the_same_request_on_the_original_ledger(self):
        self.lose_dispatch_reply()
        self.client.query_attempt.return_value = self.binding | {
            'ledgerId': LEDGER_ID, 'status': 'unknown', 'stopped': False}
        self.scheduler._observe(self.row())
        self.assertEqual(self.client.dispatch_attempt.call_args.args[0], self.first_dispatch)
        self.assertEqual(self.row()['dispatch_state'], 'accepted')

    def wire_archive(self):
        # Both paths describe a different machine. Only manifest member
        # identity and checked bytes are available to the Blackboard.
        artifact = r'X:\node-only\generated.bin'
        log = '/node-only/stdout.log'
        report = {'status': 'ok', 'result': {}, 'shutdownConfirmed': True,
                  'artifacts': [{'kind': 'file', 'location': artifact}], 'logPaths': {'stdout': log}}
        receipt = canonical_json({**{key: self.binding[key] for key in ('taskId', 'attemptId', 'generation')},
                                  'version': 2, 'createdAt': self.store.now(), 'report': report}).encode()
        files = [
            {'path': RECEIPT, 'entry': 'receipt', 'sha256': sha256(receipt).hexdigest()},
            {'path': 'generated.bin', 'entry': 'artifacts/1', 'source': artifact, 'sha256': sha256(b'artifact').hexdigest()},
            {'path': 'stdout.log', 'entry': 'artifacts/2', 'source': log, 'sha256': sha256(b'log').hexdigest()},
        ]
        manifest = {'version': 2, 'attempt': self.binding, 'archiveKind': 'normal',
                    'requestSha256': self.row()['request_sha256'], 'files': files}
        stream = BytesIO()
        with tarfile.open(fileobj=stream, mode='w') as archive:
            for entry, raw in zip(('manifest.json', 'receipt', 'artifacts/1', 'artifacts/2'),
                                  (canonical_json(manifest).encode(), receipt, b'artifact', b'log'), strict=True):
                member = tarfile.TarInfo(entry)
                member.size = len(raw)
                archive.addfile(member, BytesIO(raw))
        payload = stream.getvalue()
        self.client.pull_archive.side_effect = lambda fact, destination, timeout: destination.write_bytes(payload)
        self.client.call.return_value = {'accepted': True, 'ledgerId': LEDGER_ID}
        self.scheduler._update(self.attempt_id, 'accepted')
        return self.binding | {'ledgerId': LEDGER_ID, 'status': 'archived', 'archiveKind': 'normal',
                               'requestSha256': manifest['requestSha256'], 'receiptSha256': files[0]['sha256'],
                               'archiveSha256': sha256(payload).hexdigest(), 'archiveBytes': len(payload)}, receipt

    def wire_node_owner_archive(self):
        report = {'status': 'cancelled', 'result': {'interruptionEvidence': {'kind': 'identity-absent'},
                  'partialOutput': {'reason': 'node-owner-stop', 'verified': False, 'final': False}},
                  'shutdownConfirmed': True, 'artifacts': [], 'error': 'Stopped by node owner',
                  'terminationReason': 'node-owner-stop'}
        receipt = canonical_json({**{key: self.binding[key] for key in ('taskId', 'attemptId', 'generation')},
                                  'version': 2, 'createdAt': self.store.now(), 'report': report}).encode()
        digest = sha256(receipt).hexdigest()
        request = self.row()['request_sha256']
        manifest = {'version': 2, 'attempt': self.binding, 'archiveKind': 'interrupted',
                    'requestSha256': request,
                    'files': [{'path': RECEIPT, 'entry': 'receipt', 'sha256': digest}]}
        stream = BytesIO()
        with tarfile.open(fileobj=stream, mode='w') as archive:
            for name, raw in (('manifest.json', canonical_json(manifest).encode()), ('receipt', receipt)):
                member = tarfile.TarInfo(name)
                member.size = len(raw)
                archive.addfile(member, BytesIO(raw))
        payload = stream.getvalue()
        self.client.pull_archive.side_effect = lambda fact, destination, timeout: destination.write_bytes(payload)
        self.client.call.return_value = {'accepted': True, 'ledgerId': LEDGER_ID}
        self.scheduler._update(self.attempt_id, 'accepted')
        return self.binding | {'ledgerId': LEDGER_ID, 'status': 'archived', 'archiveKind': 'interrupted',
                               'requestSha256': request, 'receiptSha256': digest,
                               'archiveSha256': sha256(payload).hexdigest(), 'archiveBytes': len(payload),
                               'stopped': True, 'stopReason': 'identity-absent', 'cancelRequested': True,
                               'stopInitiator': 'node-owner', 'terminationReason': 'node-owner-stop'}

    def test_node_owner_stop_settles_cancelled_with_bound_archive(self):
        observation = self.wire_node_owner_archive()
        self.client.query_attempt.return_value = observation
        self.scheduler._observe(self.row())
        from hey_my_buddy.protocol.node_client import stream_transfer_timeout
        self.assertAlmostEqual(
            self.client.pull_archive.call_args.kwargs['timeout'],
            stream_transfer_timeout(observation['archiveBytes'], base_seconds=60.0),
        )
        with self.store.db.read() as connection:
            attempt = self.store._attempt_row(connection, self.attempt_id)
            result = json.loads(attempt['result_json'])
            proof = json.loads(connection.execute(
                'SELECT detail_json FROM attempt_shutdown_evidence WHERE attempt_id=?',
                (self.attempt_id,)).fetchone()[0])
        self.assertEqual(self.store.task_get({'runId': self.task_id})['task']['state'], 'cancelled')
        self.assertEqual((attempt['stop_initiator'], attempt['stop_purpose'], attempt['shutdown_confirmed']),
                         ('node-owner', 'end', 1))
        self.assertIsNotNone(attempt['cancel_requested_at'])
        self.assertEqual((result['status'], result['terminationReason']), ('cancelled', 'node-owner-stop'))
        self.assertEqual(proof['archiveSha256'], observation['archiveSha256'])
        self.assertEqual(proof['ledgerId'], LEDGER_ID)
        self.assertEqual(proof['stopInitiator'], 'node-owner')

    def test_node_owner_stop_overrides_earlier_board_stop_after_verified_archive(self):
        observation = self.wire_node_owner_archive()
        self.store.task_cancel({'runId': self.task_id, 'note': 'Board stop raced the node owner'})
        self.client.query_attempt.return_value = observation
        self.scheduler._observe(self.row())
        with self.store.db.read() as connection:
            attempt = self.store._attempt_row(connection, self.attempt_id)
        self.assertEqual(attempt['stop_initiator'], 'node-owner')
        self.assertEqual(self.store.task_get({'runId': self.task_id})['task']['state'], 'cancelled')

    def test_node_owner_stop_refuses_mismatched_observation_binding(self):
        observation = self.wire_node_owner_archive()
        self.client.query_attempt.return_value = observation | {'attemptId': str(uuid.uuid4())}
        with self.assertRaises(BoardError) as refused:
            self.scheduler._observe(self.row())
        self.assertEqual(refused.exception.code, 'NODE_RESPONSE_BINDING')
        self.client.pull_archive.assert_not_called()
        self.assertEqual(self.row()['execution_state'], 'starting')

    def test_node_owner_stop_refuses_unbound_cancel_fact(self):
        observation = self.wire_node_owner_archive()
        self.client.query_attempt.return_value = observation | {'stopInitiator': 'service'}
        with self.assertRaises(BoardError) as refused:
            self.scheduler._observe(self.row())
        self.assertEqual(refused.exception.code, 'NODE_STOP_BINDING')
        self.assertEqual(self.row()['execution_state'], 'finalizing')
        self.client.call.assert_not_called()

    def test_normal_receipt_wins_node_owner_stop_race(self):
        observation, _ = self.wire_archive()
        self.client.query_attempt.return_value = observation | {
            'stopped': True, 'stopReason': 'identity-absent', 'cancelRequested': True,
            'stopInitiator': 'node-owner'}
        self.scheduler._observe(self.row())
        with self.store.db.read() as connection:
            attempt = self.store._attempt_row(connection, self.attempt_id)
            result = json.loads(attempt['result_json'])
        self.assertEqual((result['status'], result['terminationReason']), ('ok', None))
        self.assertIsNone(attempt['stop_initiator'])
        self.assertEqual(self.store.task_get({'runId': self.task_id})['task']['state'], 'completed')

    def test_node_owner_unstarted_tombstone_waits_for_board_ack(self):
        self.scheduler._update(self.attempt_id, 'accepted')
        self.client.query_attempt.return_value = self.binding | {
            'ledgerId': LEDGER_ID, 'status': 'tombstoned', 'stopped': True,
            'stopReason': 'spawn-not-started', 'cancelRequested': True,
            'stopInitiator': 'node-owner', 'terminationReason': 'node-owner-stop'}
        self.client.call.return_value = {'accepted': True, 'status': 'cleaned', 'alreadyCleaned': False,
                                         'ledgerId': LEDGER_ID}
        self.scheduler._observe(self.row())
        with self.store.db.read() as connection:
            attempt = self.store._attempt_row(connection, self.attempt_id)
            result = json.loads(attempt['result_json'])
        self.assertEqual((result['status'], result['terminationReason']), ('cancelled', 'node-owner-stop'))
        self.assertEqual(attempt['stop_initiator'], 'node-owner')
        self.assertEqual(self.store.task_get({'runId': self.task_id})['task']['state'], 'cancelled')
        self.assertEqual(self.client.call.call_args.args, ('cleanup_archive', self.binding))

    def test_node_owner_tombstone_takes_precedence_over_a_board_pause(self):
        self.scheduler._update(self.attempt_id, 'accepted')
        with self.store.db.write() as connection:
            connection.execute("UPDATE attempts SET stop_initiator='console',stop_purpose='pause',"
                               "cancel_requested_at=? WHERE attempt_id=?", (self.store.now(), self.attempt_id))
        self.client.query_attempt.return_value = self.binding | {
            'ledgerId': LEDGER_ID, 'status': 'tombstoned', 'stopped': True,
            'stopReason': 'spawn-not-started', 'cancelRequested': True,
            'stopInitiator': 'node-owner', 'terminationReason': 'node-owner-stop'}
        self.client.call.return_value = {'accepted': True, 'status': 'cleaned', 'alreadyCleaned': False,
                                         'ledgerId': LEDGER_ID}
        self.scheduler._observe(self.row())
        with self.store.db.read() as connection:
            attempt = self.store._attempt_row(connection, self.attempt_id)
        self.assertEqual((attempt['stop_initiator'], attempt['stop_purpose']), ('node-owner', 'end'))
        self.assertEqual(json.loads(attempt['result_json'])['terminationReason'], 'node-owner-stop')
        self.assertEqual(self.store.task_get({'runId': self.task_id})['task']['state'], 'cancelled')

    def test_inconsistent_node_owner_tombstone_cannot_settle(self):
        self.scheduler._update(self.attempt_id, 'accepted')
        self.client.query_attempt.return_value = self.binding | {
            'ledgerId': LEDGER_ID, 'status': 'tombstoned', 'stopped': True,
            'stopReason': 'spawn-not-started', 'cancelRequested': True,
            'stopInitiator': 'node-owner', 'terminationReason': 'forced-stop'}
        with self.assertRaises(BoardError) as refused:
            self.scheduler._observe(self.row())
        self.assertEqual(refused.exception.code, 'NODE_STOP_BINDING')
        self.assertEqual(self.row()['shutdown_confirmed'], 0)
        self.client.call.assert_not_called()

    def test_archived_alive_remains_finalizing_and_sends_cancel_then_projects_local_paths(self):
        archive, receipt = self.wire_archive()
        self.store.task_cancel({'runId': self.task_id, 'note': 'stop the archived holder'})
        self.client.query_attempt.return_value = archive | {'stopped': False}
        self.scheduler._observe(self.row())
        self.assertEqual(self.row()['execution_state'], 'finalizing')
        self.assertEqual(self.row()['shutdown_confirmed'], 0)
        self.assertEqual([item.args[0] for item in self.client.call.call_args_list], ['cancel_attempt'])
        self.client.query_attempt.return_value = archive | {'stopped': True, 'stopReason': 'job-empty'}
        self.scheduler._observe(self.row())
        self.assertEqual([item.args[0] for item in self.client.call.call_args_list], ['cancel_attempt', 'cleanup_archive'])
        with self.store.db.read() as connection:
            attempt = self.store._attempt_row(connection, self.attempt_id)
            result = json.loads(attempt['result_json'])
            self.assertEqual(attempt['shutdown_confirmed'], 1)
        retained = self.directory / 'attempts' / self.task_id / self.attempt_id / 'node-result'
        self.assertEqual((retained / RECEIPT).read_bytes(), receipt)
        self.assertEqual(result['logPaths'], {'stdout': str(retained / 'stdout.log')})
        artifact, = result['artifacts']
        self.assertEqual(artifact['location'], str(retained / 'generated.bin'))
        self.assertEqual(artifact['contentHash'], sha256(b'artifact').hexdigest())

    def test_final_write_rechecks_dispatch_digests_after_prechecking_the_report(self):
        archive, _ = self.wire_archive()
        self.client.query_attempt.return_value = archive | {'stopped': False}
        self.scheduler._observe(self.row())
        self.client.query_attempt.return_value = archive | {'stopped': True, 'stopReason': 'identity-absent'}
        original = self.store.workflow.precheck_result
        for field in ('request_sha256', 'receipt_sha256', 'archive_sha256'):
            with self.subTest(field=field):
                before = self.row()[field]

                def replace_during_precheck(report):
                    with self.store.db.write() as connection:
                        connection.execute(f'UPDATE attempt_dispatches SET {field}=? WHERE attempt_id=?',
                                           ('0' * 64, self.attempt_id))
                    return original(report)

                with patch.object(self.store.workflow, 'precheck_result', side_effect=replace_during_precheck):
                    with self.assertRaises(BoardError) as refused:
                        self.scheduler._observe(self.row())
                self.assertEqual(refused.exception.code, 'NODE_ARCHIVE_BINDING')
                self.assertEqual(self.row()['execution_state'], 'finalizing')
                self.assertEqual(self.row()['shutdown_confirmed'], 0)
                self.client.call.assert_not_called()
                with self.store.db.write() as connection:
                    connection.execute(f'UPDATE attempt_dispatches SET {field}=? WHERE attempt_id=?',
                                       (before, self.attempt_id))
        self.client.query_attempt.return_value['stopReason'] = 'unknown'
        with self.assertRaises(BoardError) as refused:
            self.scheduler._observe(self.row())
        self.assertEqual(refused.exception.code, 'NODE_STOP_BINDING')
        self.client.call.assert_not_called()
        self.client.query_attempt.return_value['stopReason'] = 'identity-absent'
        self.scheduler._observe(self.row())
        self.assertEqual(self.client.call.call_args.args[0], 'cleanup_archive')

    def test_board_input_pre_dispatch_binds_node_attempt_digest_and_size(self):
        self.scheduler._update(self.attempt_id, 'inflight-unknown')
        reference = json.loads(self.row()['input_ref_json'])['executionInput']
        input_fact = self.binding | reference
        auth = 'a' * 64
        resource = _BoardInput(self.store, self.binding['boardId'], bridge_id=None)
        from hey_my_buddy.protocol.c4_relay import node_credential_path, write_private_json
        write_private_json(node_credential_path(self.store.directory, self.node_id), {"token": auth})
        root = self.directory / 'input-test-ipc'
        root.mkdir()
        runtime = cc.Runtime(inherit_env=False)
        self.addCleanup(runtime.shutdown, timeout=5)
        runtime.set_local_endpoint(root=None if os.name == 'nt' else str(root))
        runtime.set_server(admission_hook=resource.admit)
        registration = runtime.register(BoardInput, resource, name=BoardInput.__name__)
        raw = self.enterContext(runtime.connect(BoardInput, name=BoardInput.__name__, address=runtime.server_address()))
        for changed in ({}, {'generation': 2}, {'sizeBytes': reference['sizeBytes'] + 1},
                        {'sha256': '0' * 64}, {'path': 'forbidden'}, {'nodeId': str(uuid.uuid4())}):
            with self.subTest(changed=changed):
                fact = input_fact | changed
                metadata = {BOARD_ID_METADATA: fact['boardId'], NODE_ID_METADATA: fact['nodeId'],
                            INPUT_BINDING_METADATA: canonical_json(fact), 'token': auth}
                if changed:
                    with cc.with_call_options(raw, metadata=metadata) as client, encode_envelope(fact) as request:
                        with self.assertRaises(AdmissionDenied) as denied:
                            with client.pull_input(request) as stream:
                                next(stream)
                    self.assertEqual(denied.exception.transport_phase, 'pre_dispatch')
                else:
                    with cc.with_call_options(raw, metadata=metadata) as client, encode_envelope(fact) as request:
                        with client.pull_input(request) as stream:
                            data = bytearray()
                            for seq, chunk in enumerate(stream):
                                with chunk:
                                    actual, block = decode_chunk(chunk)
                                    self.assertEqual(actual, seq)
                                    data.extend(block)
                    self.assertEqual(len(data), reference['sizeBytes'])
                    self.assertEqual(sha256(data).hexdigest(), reference['sha256'])
        self.assertEqual(registration.active_subscribers, 0)
