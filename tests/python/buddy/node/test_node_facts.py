"""Node-owned probe, inquiry, session, and stop facts."""
from io import BytesIO
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch
import uuid

from c_two.error import ResourceExecutionError

from hey_my_buddy.buddy.node.archive import Archives, publish_fact
from hey_my_buddy.buddy.node.daemon import NodeRuntime, _BoardControl
from hey_my_buddy.buddy.node.ledger import Attempt
from hey_my_buddy.buddy.node.supervisor import Supervisor
from hey_my_buddy.errors import BoardError
from hey_my_buddy.json_codec import canonical_json
from hey_my_buddy.private_dirs import ensure_private_dir, micro_task_root, session_record_path
from hey_my_buddy.protocol.execution import RECEIPT, fsync_json, receipt_reference
from hey_my_buddy.protocol.node_control import decode_envelope


BOARD_A = str(uuid.UUID(int=1))
BOARD_B = str(uuid.UUID(int=2))
NODE = str(uuid.UUID(int=3))


class NodeFactsTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(dir=os.environ["HMB_CHECKS_TMPDIR"]))).resolve()
        fsync_json(self.root / 'node-config.json', {
            'nodeId': NODE, 'nodeName': 'fixture', 'capacity': 4,
            'boards': {BOARD_A: 'a' * 64, BOARD_B: 'b' * 64},
        })
        self.node = NodeRuntime(self.root)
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
            'stateDir': str(state), 'remote': True, 'claim': {'task': {'spec': {'adapter': 'codex', 'cwd': str(state)}},
                                            'turn': {'turnId': 't', 'input': {
                                                'version': 5, 'context': {},
                                                'executionWorkspace': {'kind': 'none', 'path': str(state),
                                                                       'projectId': 'fixture', 'projectKind': 'folder',
                                                                       'access': 'read', 'integrator': {'role': 'host'}},
                                            }}},
        })
        return key, files, state

    def call(self, method, fact):
        with patch.object(self.control, '_decode', return_value=fact):
            with getattr(self.control, method)(None) as response:
                return decode_envelope(response)

    def call_on(self, control, method, fact):
        with patch.object(control, '_decode', return_value=fact):
            with getattr(control, method)(None) as response:
                return decode_envelope(response)

    def test_node_info_uses_the_board_platform_vocabulary(self):
        view = self.call("node_info", {"boardId": BOARD_A, "nodeId": NODE})
        self.assertEqual(view["platform"], sys.platform)

    def test_portable_launch_refuses_malformed_json_shapes_before_materialization(self):
        from hey_my_buddy.buddy.node.workspace import prepare_input

        key, _files, state = self.attempt(BOARD_A)
        turn = {"version": 4, "context": {"delegationAuthority": False},
                "executionWorkspace": {"workspaceId": "ws-" + "1" * 32}}
        claim = {"task": {"spec": {"adapter": "codex"}}, "turn": {"input": turn, "priorSessions": []}}
        material = {"binding": key.fact(), "remote": True, "claim": claim,
                    "sessionGroupId": None, "workspaceBundle": []}
        cases = (
            [],
            material | {"claim": "wrong"},
            material | {"claim": claim | {"turn": []}},
            material | {"claim": claim | {"turn": {"input": "", "priorSessions": []}}},
            material | {"claim": claim | {"turn": {"input": turn, "priorSessions": [1]}}},
            material,
            material | {"workspaceBundle": {"sha256": 1}},
            material | {"workspaceBundle": {"sha256": "a" * 64, "workspaceId": turn["executionWorkspace"]["workspaceId"],
                                            "cwd": []}},
        )
        download = self.root / "input.tar"
        for malformed in cases:
            with self.subTest(malformed=malformed):
                with tarfile.open(download, "w") as archive:
                    for name, data in (("execution-input.json", canonical_json(malformed).encode()),
                                       ("workspace.bundle", b"")):
                        entry = tarfile.TarInfo(name)
                        entry.size = len(data)
                        archive.addfile(entry, BytesIO(data))
                with self.assertRaises(ValueError):
                    prepare_input(key, state, download, self.node.workspaces, turn["executionWorkspace"]["workspaceId"])
        self.assertFalse((state / "workspaces").exists())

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

    def test_a_second_board_never_claims_or_deletes_an_owned_native_session(self):
        first, files, _ = self.attempt(BOARD_A)
        second, other_files, _ = self.attempt(BOARD_B)
        progress = publish_fact(files, 'progress.json', b'{"sessionId":"owned-session"}')
        self.node.supervisor.submit_progress(first, first.fact() | {'progress': progress})
        self.assertTrue(self.node.ledger.owns_session(BOARD_A, 'codex', 'owned-session'))
        self.node.ledger.progress(second, {'identityConfirmed': True})
        clashing = publish_fact(other_files, 'progress.json', b'{"sessionId":"owned-session"}')
        self.node.supervisor.submit_progress(second, second.fact() | {'progress': clashing})
        self.assertFalse(self.node.ledger.owns_session(BOARD_B, 'codex', 'owned-session'))
        fsync_json(other_files / RECEIPT, {
            'version': 2, 'taskId': second.task_id, 'attemptId': second.attempt_id, 'generation': second.generation,
            'createdAt': '2000-01-01T00:00:00Z', 'report': {'status': 'ok', 'result': {'sessionId': 'owned-session'}},
        })
        self.node.archives.submit(second, receipt_reference(other_files), [])
        self.assertFalse(self.node.ledger.owns_session(BOARD_B, 'codex', 'owned-session'))
        sessions = [{'harness': 'codex', 'sessionId': 'owned-session'}]
        adapter = Mock()
        adapter.delete_sessions.return_value = {'owned-session': 'deleted'}
        with patch('hey_my_buddy.buddy.node.daemon.registry.adapter', return_value=adapter) as factory:
            right = self.call('delete_sessions', {'boardId': BOARD_B, 'nodeId': NODE, 'sessions': sessions})
        self.assertEqual(right['deleted'], [])
        factory.assert_not_called()
        with patch('hey_my_buddy.buddy.node.daemon.registry.adapter', return_value=adapter):
            left = self.call('delete_sessions', {'boardId': BOARD_A, 'nodeId': NODE, 'sessions': sessions})
        self.assertEqual(left['deleted'], sessions)
        self.assertTrue(self.node.ledger.owns_session(BOARD_A, 'codex', 'owned-session'))

    def test_a_dedicated_local_node_trusts_its_boards_proven_session_list(self):
        local = NodeRuntime(self.root, local_board_id=BOARD_A, board_state=self.root / 'boards' / BOARD_A)
        local._load()
        self.addCleanup(local.ledger.close)
        sessions = [{'harness': 'codex', 'sessionId': 'pre-upgrade-session'}]
        adapter = Mock()
        adapter.delete_sessions.return_value = {'pre-upgrade-session': 'deleted'}
        with patch('hey_my_buddy.buddy.node.daemon.registry.adapter', return_value=adapter):
            fact = self.call_on(_BoardControl(local), 'delete_sessions',
                                {'boardId': BOARD_A, 'nodeId': NODE, 'sessions': sessions})
        self.assertEqual(fact['deleted'], sessions)
        adapter.delete_sessions.assert_called_once_with(['pre-upgrade-session'],
                                                        state_dir=self.root / 'boards' / BOARD_A)

    def test_remote_deletion_removes_board_material_and_keeps_foreign_boards_isolated(self):
        state_a = ensure_private_dir(self.root / 'boards' / BOARD_A)
        state_b = ensure_private_dir(self.root / 'boards' / BOARD_B)
        task, foreign, attempt_id = str(uuid.uuid4()), str(uuid.uuid4()), str(uuid.uuid4())
        group = f'run:{attempt_id}'
        root_a = micro_task_root(state_a, 'codex', task)
        (root_a / 'native').mkdir(parents=True)
        (root_a / 'native' / 'history.jsonl').write_bytes(b'history\n')
        record = session_record_path(state_a, group, attempt_id)
        record.parent.mkdir(parents=True)
        record.write_bytes(b'{"turn":1}\n')
        evidence = ensure_private_dir(self.root / 'boards' / BOARD_A / 'attempts' / task / attempt_id)
        (evidence / 'execution.stdout.log').write_bytes(b'log\n')
        foreign_root = micro_task_root(state_b, 'codex', foreign)
        (foreign_root / 'native').mkdir(parents=True)
        foreign_record = session_record_path(state_b, group, attempt_id)
        foreign_record.parent.mkdir(parents=True)
        foreign_record.write_bytes(b'{"turn":1}\n')
        foreign_evidence = ensure_private_dir(self.root / 'boards' / BOARD_B / 'attempts' / foreign / attempt_id)
        (foreign_evidence / 'execution.stdout.log').write_bytes(b'log\n')

        active = Attempt(BOARD_A, NODE, task, str(uuid.uuid4()), 1)
        self.node.ledger.dispatch(active, active.fact() | {'requestSha256': 'd' * 64},
                                  draining=self.node.draining)
        fact = {'boardId': BOARD_A, 'nodeId': NODE, 'sessions': [],
                'privateRoots': [{'harness': 'codex', 'taskId': task}],
                'sessionRecords': [{'group': group, 'attemptId': attempt_id}],
                'attemptTasks': [task]}
        with self.assertRaises(ResourceExecutionError) as busy:
            self.call('delete_sessions', fact)
        self.assertEqual(busy.exception.details["error_code"], "NODE_ATTEMPT_ACTIVE")
        self.node.ledger.cancel(active, {})
        self.node.archives.observe_stop(active, 'spawn-not-started', None)
        self.call('delete_sessions', fact)
        self.assertFalse(root_a.exists())
        self.assertFalse(record.exists())
        self.assertFalse((self.root / 'boards' / BOARD_A / 'attempts' / task).exists())
        self.assertTrue(foreign_root.exists())
        self.assertTrue(foreign_record.exists())
        self.assertTrue(foreign_evidence.exists())

    def test_remote_rpc_failures_keep_codes_and_omit_node_paths(self):
        key, _, state = self.attempt(BOARD_A)
        fact = key.fact()
        _, repository = self.node.workspaces.git_cache(state, BOARD_A, "a" * 64, None, None, create_for="b" * 40)
        with (patch.object(self.node.workspaces, "_verified_cache", return_value=repository),
              patch("hey_my_buddy.buddy.node.daemon.subprocess.run",
                    side_effect=subprocess.CalledProcessError(1, ["git", str(repository)]))):
            with self.assertRaises(ResourceExecutionError) as failed:
                self.call("repo_refs", {"boardId": BOARD_A, "nodeId": NODE, "projectId": "a" * 64})
        self.assertEqual(failed.exception.details, {"error_code": "NODE_GIT_FAILED"})
        self.assertIn("repository cache query failed", str(failed.exception))
        self.assertNotIn(str(self.root), str(failed.exception))

        with patch.object(self.node.archives, "cleanup", side_effect=PermissionError(13, "Permission denied", str(state))):
            with self.assertRaises(ResourceExecutionError) as failed:
                self.call("cleanup_archive", fact | {"archiveSha256": "0" * 64})
        self.assertEqual(failed.exception.details, {"error_code": "NODE_IO_ERROR"})
        self.assertIn("Permission denied", str(failed.exception))
        self.assertNotIn(str(self.root), str(failed.exception))

        with patch.object(self.control, "_deletion_paths",
                          side_effect=BoardError("NODE_FILE_OUTSIDE_ROOT", f"Cannot delete {state}", path=str(state))):
            with self.assertRaises(ResourceExecutionError) as failed:
                self.call("delete_sessions", fact | {"sessions": []})
        self.assertEqual(failed.exception.details, {"error_code": "NODE_FILE_OUTSIDE_ROOT"})
        self.assertIn("Cannot delete <remote-node>", str(failed.exception))
        self.assertNotIn(str(self.root), str(failed.exception))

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


class UnifiedNodeIsolationTests(unittest.TestCase):
    def test_two_boards_with_the_same_attempt_keep_evidence_and_sessions_after_restart(self):
        import c_two as cc
        from contextlib import ExitStack
        from hey_my_buddy.buddy.node.daemon import _ExecutionSink
        from hey_my_buddy.cli.daemon import LocalNode
        from hey_my_buddy.protocol.node_client import NodeClient, NodeEndpoint, NodeTarget
        from hey_my_buddy.protocol.node_control import NodeControl, dispatch_request_digest

        parent = Path(self.enterContext(TemporaryDirectory(dir=os.environ["HMB_CHECKS_TMPDIR"]))).resolve()
        root = ensure_private_dir(parent / "local-node")
        state = ensure_private_dir(root / "private-local-board")
        other_state = ensure_private_dir(root / "boards" / BOARD_B)
        tokens = {BOARD_A: "a" * 64, BOARD_B: "b" * 64}
        bridge_id = str(uuid.uuid4())
        boards = {BOARD_A: tokens[BOARD_A], BOARD_B: {"token": tokens[BOARD_B], "bridgeId": bridge_id,
                  "peerNodeId": str(uuid.uuid4()), "peerNodeName": "fixture", "pairedAt": "now", "state": "active"}}
        fsync_json(root / "node-config.json", {"nodeId": NODE, "nodeName": "fixture",
                                             "capacity": 2, "boards": boards})
        task_id, attempt_id = str(uuid.uuid4()), str(uuid.uuid4())
        local_key = Attempt(BOARD_A, NODE, task_id, attempt_id, 1)
        remote_key = Attempt(BOARD_B, NODE, task_id, attempt_id, 1)
        local_session = {"harness": "codex", "sessionId": "local-native"}
        remote_session = {"harness": "codex", "sessionId": "remote-native"}
        local_callback = Mock(return_value={"accepted": True})
        updating = False

        def start(stack):
            runtime = NodeRuntime(root, local_board_id=BOARD_A, board_state=state,
                                  execution_operations={"maintenance_answer": local_callback},
                                  upgrading=lambda: updating)
            runtime.start()
            stack.callback(runtime.close)
            _, endpoint = runtime._register(stack, NodeControl, runtime.control, "test-ipc",
                                             lambda context: runtime._board_admission(context, bridge_id=bridge_id))
            def client(board):
                endpoint_factory = lambda: NodeEndpoint(NODE, endpoint["address"], endpoint["ipcRoot"], endpoint["name"])
                proxy = NodeClient(board, {NODE: NodeTarget(tokens[board], endpoint_factory)})
                stack.callback(proxy.close)
                return proxy
            return runtime, LocalNode(runtime, NODE), client(BOARD_B), client(BOARD_A)

        def prepare(key, directory, *, remote, session):
            files = ensure_private_dir(key.directory(root) / "files")
            fsync_json(files / "execution-input.json", {
                "stateDir": str(directory), "remote": remote,
                "claim": {"task": {"spec": {"adapter": "codex", "cwd": str(directory)}},
                          "turn": {"turnId": "t", "input": {"version": 5, "executionWorkspace": {
                              "kind": "none", "path": str(directory), "projectId": "fixture",
                              "projectKind": "folder", "access": "read", "integrator": {"role": "host"},
                          }}}},
            })
            log_dir = ensure_private_dir(directory / "attempts" / task_id / attempt_id)
            (log_dir / "execution.stdout.log").write_text(str(state / "only-local-visible"), encoding="utf-8")
            fsync_json(files / RECEIPT, {
                "version": 2, "taskId": task_id, "attemptId": attempt_id, "generation": 1,
                "createdAt": "2000-01-01T00:00:00Z",
                "report": {"status": "ok", "result": {"sessionId": session["sessionId"]}},
            })
            return files

        reference = {"sha256": "b" * 64, "sizeBytes": 1}
        launch_local = local_key.fact() | {"executionInput": reference}
        launch_remote = remote_key.fact() | {"executionInput": reference, "allocationId": "ws-" + "a" * 32}
        # The test controls the attempt's execution boundary. The real ledger,
        # RPC admission, archive publication and shutdown/reopen paths run here.
        with patch.object(Supervisor, "tick"):
            with ExitStack() as first:
                node, local, remote, spoof = start(first)
                ledger = node.ledger.ledger_id
                with self.assertRaises(cc.error.AdmissionDenied) as denied:
                    spoof.call("node_info", local.binding)
                self.assertEqual(denied.exception.code, 724)
                updating = True
                with self.assertRaises(cc.error.ResourceExecutionError) as fenced:
                    remote.dispatch_attempt(launch_remote | {"requestSha256": dispatch_request_digest(launch_remote),
                                                             "ledgerId": ledger})
                self.assertEqual(fenced.exception.details["error_code"], "UPGRADE_IN_PROGRESS")
                updating = False
                for client, launch in ((local, launch_local), (remote, launch_remote)):
                    self.assertEqual(client.dispatch_attempt(launch | {"requestSha256": dispatch_request_digest(launch),
                                                                       "ledgerId": ledger})["status"], "accepted")
                local_files = prepare(local_key, state, remote=False, session=local_session)
                remote_files = prepare(remote_key, other_state, remote=True, session=remote_session)
                node.ledger.progress(local_key, {"identityConfirmed": True})
                node.archives.submit(local_key, receipt_reference(local_files), [])
                remote.call("cancel_attempt", remote_key.fact() | {"force": True, "ledgerId": ledger})
                self.assertFalse(local.query_attempt(local_key.fact())["cancelRequested"])
                self.assertTrue(remote.query_attempt(remote_key.fact())["cancelRequested"])

            with ExitStack() as second:
                node, local, remote, _ = start(second)
                self.assertEqual(node.ledger.ledger_id, ledger)
                self.assertTrue(remote.query_attempt(remote_key.fact())["cancelRequested"])
                self.assertFalse(local.query_attempt(local_key.fact())["cancelRequested"])
                self.assertNotEqual(local_key.directory(root), remote_key.directory(root))
                node.ledger.progress(remote_key, {"identityConfirmed": True})
                node.archives.submit(remote_key, receipt_reference(remote_files), [])
                for key in (local_key, remote_key):
                    node.archives.observe_stop(key, "identity-absent", 0)

                downloads = {}
                for client, key in ((local, local_key), (remote, remote_key)):
                    view = client.query_attempt(key.fact())
                    self.assertEqual((view["status"], view["stopped"]), ("archived", True))
                    payload = client.pull_archive(key.fact() | {"archiveSha256": view["archiveSha256"]},
                                                  parent / f"{key.board_id}.tar").read_bytes()
                    downloads[key.board_id] = payload
                    self.assertIn(key.board_id.encode(), payload)
                self.assertIn(str(state).encode(), downloads[BOARD_A])
                self.assertNotIn(str(state).encode(), downloads[BOARD_B])
                self.assertNotIn(str(other_state).encode(), downloads[BOARD_B])
                self.assertNotIn(BOARD_A.encode(), downloads[BOARD_B])
                foreign_archive = remote_key.fact() | {
                    "archiveSha256": remote.query_attempt(remote_key.fact())["archiveSha256"],
                }
                with self.assertRaisesRegex(ValueError, "another board"):
                    local.pull_archive(foreign_archive, parent / "foreign.tar")

                sink = _ExecutionSink(node)
                with patch.object(sink, "_decode", return_value=(remote_key, remote_key.fact())):
                    with sink.maintenance_answer(None) as response:
                        self.assertEqual(decode_envelope(response)["error"]["code"], "NODE_EXECUTION_OPERATION_UNBOUND")
                local_callback.assert_not_called()
                with patch.object(sink, "_decode", return_value=(local_key, local_key.fact())):
                    with sink.maintenance_answer(None) as response:
                        self.assertTrue(decode_envelope(response)["accepted"])
                local_callback.assert_called_once()

                def remove(identifiers, *, state_dir):
                    for identifier in identifiers:
                        (state_dir / identifier).unlink()
                    return dict.fromkeys(identifiers, "deleted")
                (state / local_session["sessionId"]).touch()
                (other_state / remote_session["sessionId"]).touch()
                adapter = Mock()
                adapter.delete_sessions.side_effect = remove
                with patch("hey_my_buddy.buddy.node.daemon.registry.adapter", return_value=adapter):
                    self.assertEqual(remote.call("delete_sessions", {
                        "boardId": BOARD_B, "nodeId": NODE, "sessions": [local_session, remote_session],
                    })["deleted"], [remote_session])
                    self.assertTrue((state / local_session["sessionId"]).exists())
                    self.assertFalse((other_state / remote_session["sessionId"]).exists())
                    self.assertEqual(local.call("delete_sessions", sessions=[local_session])["deleted"], [local_session])

                view = remote.query_attempt(remote_key.fact())
                self.assertTrue(remote.call("cleanup_archive", remote_key.fact() | {
                    "archiveSha256": view["archiveSha256"],
                })["accepted"])
                self.assertEqual(local.query_attempt(local_key.fact())["status"], "archived")
                self.assertTrue(local_files.exists())
                self.assertFalse(remote_files.exists())
