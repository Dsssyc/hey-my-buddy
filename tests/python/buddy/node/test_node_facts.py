"""Node-owned probe, inquiry, session, and stop facts."""
import hashlib
import json
import os
from pathlib import Path
import tarfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
import uuid

from hey_my_buddy.buddy.node.archive import Archives, publish_fact
from hey_my_buddy.buddy.node.daemon import NodeDaemon, _BoardControl
from hey_my_buddy.buddy.node.ledger import Attempt
from hey_my_buddy.buddy.node.supervisor import Supervisor
from hey_my_buddy.errors import BoardError
from hey_my_buddy.json_codec import canonical_json
from hey_my_buddy.private_dirs import ensure_private_dir
from hey_my_buddy.protocol.execution import RECEIPT, fsync_json, receipt_reference
from hey_my_buddy.protocol.node_control import decode_envelope


BOARD_A = str(uuid.UUID(int=1))
BOARD_B = str(uuid.UUID(int=2))
NODE = str(uuid.UUID(int=3))


class NodeFactsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(dir=os.environ["HMB_CHECKS_TMPDIR"]))).resolve()
        fsync_json(self.root / 'node-config.json', {
            'nodeId': NODE, 'nodeAlias': 'fixture', 'capacity': 4,
            'boards': {BOARD_A: 'a' * 64, BOARD_B: 'b' * 64},
        })
        self.node = NodeDaemon(self.root)
        self.node._load()
        self.addCleanup(self.node.ledger.close)
        self.node.archives = Archives(self.root, self.node.ledger)
        self.node.supervisor = Supervisor(self.root, self.node.ledger, self.node.archives, self.node.draining)
        self.addCleanup(self.node.supervisor.close)
        self.control = _BoardControl(self.node)

    def attempt(self, board):
        key = Attempt(board, NODE, str(uuid.uuid4()), str(uuid.uuid4()), 1)
        self.node.ledger.dispatch(key, key.fact() | {'requestSha256': 'a' * 64}, draining=self.node.draining)
        files = ensure_private_dir(key.directory(self.root) / 'files')
        state = ensure_private_dir(self.root / 'boards' / board)
        fsync_json(files / 'execution-input.json', {
            'stateDir': str(state), 'claim': {'task': {'spec': {'adapter': 'codex'}},
                                            'turn': {'turnId': 't'}},
        })
        return key, files, state

    def call(self, method, fact):
        with patch.object(self.control, '_decode', return_value=fact):
            with getattr(self.control, method)(None) as response:
                return decode_envelope(response)

    def test_preflight_replays_one_retry_and_never_conflates_harness_and_process_observations(self):
        key, _files, _state = self.attempt(BOARD_A)
        first = key.fact() | {'commandId': 'prepare'}
        with patch('hey_my_buddy.buddy.node.daemon.discovery.discover',
                   side_effect=[{'harness': 'codex', 'status': 'unknown'}, {'harness': 'codex', 'status': 'ready'}]) as probe:
            unknown = self.node.prepare_harness(key, first)
            self.assertEqual(self.node.prepare_harness(key, first), unknown)
            view = self.call('query_attempt', key.fact())
            self.assertTrue(view['harnessProbeUnknown'])
            self.assertFalse(view['probeUnknown'])
            retry = key.fact() | {'commandId': 'retry', 'retry': True,
                                  'healthRevision': unknown['harness']['revision']}
            ready = self.node.prepare_harness(key, retry)
            self.assertGreater(ready['harness']['revision'], unknown['harness']['revision'])
            self.assertEqual(self.node.prepare_harness(key, retry), ready)
            with self.assertRaises(BoardError) as exhausted:
                self.node.prepare_harness(key, retry | {'commandId': 'retry-again'})
            self.assertEqual(exhausted.exception.code, 'HARNESS_RETRY_EXHAUSTED')
            failed = key.fact() | {'commandId': 'failed', 'failedOnly': True,
                                   'healthRevision': ready['harness']['revision']}
            invalidated = self.node.prepare_harness(key, failed)
            self.assertEqual(invalidated['harness']['status'], 'unhealthy')
            self.assertGreater(invalidated['harness']['revision'], ready['harness']['revision'])
            self.assertEqual(self.node.prepare_harness(key, failed), invalidated)
            self.assertEqual(probe.call_count, 2)
        self.node.ledger.set_probe(key, True)
        view = self.call('query_attempt', key.fact())
        self.assertFalse(view['harnessProbeUnknown'])
        self.assertTrue(view['probeUnknown'])

    def test_sessions_reported_by_progress_and_result_can_only_be_deleted_by_their_board(self):
        first, files, _ = self.attempt(BOARD_A)
        second, other_files, _ = self.attempt(BOARD_B)
        progress = publish_fact(files, 'progress.json', b'{"sessionId":"from-progress","message":"working"}')
        self.node.supervisor.submit_progress(first, first.fact() | {'progress': progress})
        view = self.call('query_attempt', first.fact())
        self.assertEqual(view['progress'], {'sessionId': 'from-progress', 'message': 'working'})

        self.node.ledger.progress(second, {'identityConfirmed': True})
        fsync_json(other_files / RECEIPT, {
            'version': 2, 'taskId': second.task_id, 'attemptId': second.attempt_id, 'generation': second.generation,
            'createdAt': '2000-01-01T00:00:00Z', 'report': {'status': 'ok', 'result': {'sessionId': 'from-result'}},
        })
        self.node.archives.submit(second, receipt_reference(other_files), [])
        sessions = [{'harness': 'codex', 'sessionId': name} for name in ('from-progress', 'from-result', 'unbound')]
        adapter = Mock()
        adapter.delete_sessions.side_effect = lambda identifiers, state_dir: {name: 'deleted' for name in identifiers}
        with patch('hey_my_buddy.buddy.node.daemon.registry.adapter', return_value=adapter):
            left = self.call('delete_sessions', {'boardId': BOARD_A, 'nodeId': NODE, 'sessions': sessions})
            right = self.call('delete_sessions', {'boardId': BOARD_B, 'nodeId': NODE, 'sessions': sessions})
        self.assertEqual(left['deleted'], sessions[:1])
        self.assertEqual(right['deleted'], sessions[1:2])
        self.assertEqual([call.args[0] for call in adapter.delete_sessions.call_args_list],
                         [['from-progress'], ['from-result']])

    def test_observe_replies_with_inline_live_snapshot_and_committed_question(self):
        key, _files, state = self.attempt(BOARD_A)
        self.node.ledger.progress(key, {'liveEndpoint': 'execution-live.json'})
        client = Mock()
        client.observe.return_value = {'observed': True, 'activity': {'phase': 'running'}}
        question = 'progress?'
        question_sha = hashlib.sha256(question.encode()).hexdigest()
        inquiry = 'inq-' + question_sha
        path = ensure_private_dir(state / 'attempts' / key.task_id / key.attempt_id) / 'inquiry.results.jsonl'
        path.write_text(canonical_json(key.fact() | {
            'version': 2, 'turnId': 't', 'inquiryId': inquiry, 'question': question, 'questionSha256': question_sha,
            'state': 'answered', 'delivery': {'via': 'fixture'}, 'answer': {'text': 'committed'},
        }) + '\n', encoding='utf-8')
        with patch.object(self.node.supervisor, 'live_endpoint', return_value=client):
            fact = self.call('send_inquiry', key.fact() | {'mode': 'observe', 'inquiryId': inquiry})
        self.assertEqual(fact['result'], client.observe.return_value)
        self.assertEqual(fact['inquiry']['questionSha256'], question_sha)
        self.assertEqual(fact['inquiry']['state'], 'answered')
        self.assertEqual(fact['inquiry']['delivery']['via'], 'fixture')
        self.assertEqual(fact['inquiry']['answer']['text'], 'committed')
        self.assertNotIn('resultFile', fact)

    def test_job_empty_survives_stopped_pending_seal_and_interrupted_archive(self):
        key = Attempt(BOARD_A, NODE, str(uuid.uuid4()), str(uuid.uuid4()), 1)
        self.node.ledger.dispatch(key, key.fact() | {'requestSha256': 'c' * 64}, draining=self.node.draining)
        self.node.archives.observe_stop(key, 'job-empty', 1)
        pending = self.call('query_attempt', key.fact())
        self.assertEqual((pending['status'], pending['stopped'], pending['stopReason']),
                         ('sealing', True, 'job-empty'))
        recovered = Archives(self.root, self.node.ledger)
        recovered.recover()
        recovered.finish_sealing(key)
        archived = self.call('query_attempt', key.fact())
        self.assertEqual((archived['archiveKind'], archived['stopReason']), ('interrupted', 'job-empty'))
        with recovered.open(key, archived['archiveSha256']) as stream, tarfile.open(fileobj=stream) as archive:
            with archive.extractfile('receipt') as receipt:
                report = json.load(receipt)['report']
        self.assertEqual(report['status'], 'failed')
        self.assertEqual(report['result']['interruptionEvidence'], {'kind': 'job-empty'})
