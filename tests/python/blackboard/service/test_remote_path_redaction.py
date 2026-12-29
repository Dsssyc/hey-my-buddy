"""Project real node archives and historical receipts through the Board and console."""
from hashlib import sha256
import json
import os
import tarfile
import tempfile
from pathlib import Path
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import uuid

from blackboard.tasks.test_workflow import WorkflowTestCase
from console.test_console import Browser
from support import cleanup_fixture_tree

from hey_my_buddy import workspace
from hey_my_buddy.blackboard.service.execution_scheduler import ExecutionScheduler
from hey_my_buddy.blackboard.service.portable_dispatch import _bundle
from hey_my_buddy.blackboard.service.portable_result import project_report
from hey_my_buddy.blackboard.store.db import board_id
from hey_my_buddy.buddy.harnesses.base import ExecutionContext
from hey_my_buddy.buddy.harnesses.inquiry_bridge import InquiryBridge
from hey_my_buddy.buddy.harnesses.session_record import SessionRecord
from hey_my_buddy.buddy.node.archive import Archives
from hey_my_buddy.buddy.node.ledger import Attempt, Ledger, archive_view, stop_view
from hey_my_buddy.buddy.node.managed_workspaces import ManagedWorkspaces
from hey_my_buddy.buddy.node.workspace import _materialize, portable_seal
from hey_my_buddy.buddy.roles.attention import AttentionRecorder
from hey_my_buddy.buddy.roles.run_execution import _artifacts, _worker_result
from hey_my_buddy.buddy.runtime.execution import Execution
from hey_my_buddy.paths import native_path
from hey_my_buddy.private_dirs import attempt_root, ensure_private_dir, session_record_path
from hey_my_buddy.protocol.execution import RECEIPT, fsync_json, receipt_reference
from hey_my_buddy.errors import BoardError
from hey_my_buddy.protocol.node_client import unpack_execution_archive
from hey_my_buddy.protocol.session_content import MessageChunk, TextContent
from hey_my_buddy.protocol.workspace_manifest import manifest_ref, read_record_reference


class RemotePathRedactionTests(WorkflowTestCase):
    def remote_fixture(self, *, settled=False):
        board = self.board()
        host = self.workdir("host-folder")
        run = self.submit(board, cwd=str(host), kind="none", access="read")
        admitted = self.claim(board, run_id=run["runId"])
        claim = admitted["claim"]
        task_id, attempt_id = run["runId"], claim["attempt"]["attemptId"]
        if settled:
            self.finish_turn(board, admitted, seal=False)
        root = Path(tempfile.mkdtemp(prefix="np-", dir=self.directory.parent)).resolve()
        os.chmod(root, 0o700)
        self.addCleanup(cleanup_fixture_tree, root)
        node_id = str(uuid.uuid4())
        ledger = Ledger(root / "ledger.sqlite3", node_id, 1)
        self.addCleanup(ledger.close)
        with board.store.db.write() as db:
            key = Attempt(board_id(db), node_id, task_id, attempt_id, 1)
            db.execute("INSERT INTO execution_nodes(node_id,node_name,platform,arch,ledger_id,created_at,updated_at)"
                       " VALUES(?,'redaction remote','test','test',?,'now','now')", (node_id, ledger.ledger_id))
            db.execute("UPDATE attempts SET node_id=? WHERE attempt_id=?", (node_id, attempt_id))
            db.execute("UPDATE workflow_runs SET target_node_id=? WHERE run_id=?", (node_id, task_id))
            row = db.execute("SELECT session_group_id FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
        return board, admitted, key, host, root, ledger, row["session_group_id"]

    def test_remote_receipt_archive_and_console_never_expose_node_paths(self):
        board, admitted, key, host, root, ledger, group = self.remote_fixture()
        claim = admitted["claim"]
        files = ensure_private_dir(key.directory(root) / "files")
        state = root / "boards" / key.board_id
        record_path = session_record_path(state, group, key.attempt_id)
        fsync_json(files / "execution-input.json", {"claim": claim, "remote": True, "stateDir": str(state),
                                                   "sessionRecordPath": str(record_path)})
        execution = Execution(claim, state, "", remote=True, directory=files)
        evidence = ensure_private_dir(execution.evidence_directory)
        logs = {}
        for stream in ("stdout", "stderr"):
            path = evidence / f"execution.{stream}.log"
            native_path(path).write_text(f"opened {state / 'config'} from {host}\n")
            logs[stream] = "board/" + path.relative_to(state).as_posix()

        display = SessionRecord(record_path, key.attempt_id, redactor=execution.redactor)
        display.append(MessageChunk(session_update="agent_message_chunk",
                                    content=TextContent(text=f"Working in {state / 'config'} from {host}")))
        display.close()
        attention = AttentionRecorder(evidence / "attention.json", identity=claim["turn"]["input"],
                                      redactor=execution.redactor)
        attention.record({"operation": f"read {root / 'restricted'}"})
        turn = self.turn_record(admitted)
        turn["outcome"]["summary"] = execution.redactor.redact_text(f"Viewed {state / 'config'} from {host}")
        fsync_json(evidence / "turn-output.json", turn)
        context = ExecutionContext(key.task_id, key.attempt_id, 1, claim["task"]["spec"], evidence, {},
                                   {"HMB_STATE_DIR": str(state)}, remote=True, redactor=execution.redactor)
        local = ExecutionContext(key.task_id, key.attempt_id, 1, claim["task"]["spec"], evidence, {},
                                 {"HMB_STATE_DIR": str(state)})
        self.assertIn(root.name, local.wire_path(evidence / "turn-output.json"))
        self.assertEqual(context.wire_path(evidence / "turn-output.json"),
                         f"board/attempts/{key.task_id}/{key.attempt_id}/turn-output.json")
        result = {"status": "ok", "turn": turn, "nativeAttention": {"last": attention.requests[0]},
                  "deniedOperationSummary": f"read {root / 'restricted'}",
                  "harnessAttempts": [{"retry": False, "harness": {"version": "9.0", "executable": str(root / "dsh")}}]}
        execution.receipt(claim, {
            "status": "ok", "result": result, "terminationReason": "completed", "exitCode": 0,
            "artifacts": _artifacts(context), "logPaths": logs, "shutdownConfirmed": True,
        }, files)

        store = board.store
        with store.db.write() as db:
            digest = sha256(b"frozen test dispatch").hexdigest()
            store.insert_attempt_dispatch(db, key.attempt_id, digest, {"executionInput": {}})
            store.update_attempt_dispatch(db, key.attempt_id, dispatch_state="accepted")
        ledger.dispatch(key, {"requestSha256": digest}, draining=Event())
        ledger.progress(key, {"identityConfirmed": True})
        archives = Archives(root, ledger)
        archives.submit(key, receipt_reference(files), [])
        archives.observe_stop(key, "identity-absent", 0)
        row = ledger.get(key)
        with archives.open(key, row["archive_sha256"]) as stream:
            archive_bytes = stream.read()
        self.assertNotIn(root.name.encode(), archive_bytes)
        self.assertNotIn(host.name.encode(), archive_bytes)
        node_receipt = native_path(files / RECEIPT).read_bytes()

        client = Mock()
        client.pull_archive.side_effect = lambda fact, path, **kwargs: path.write_bytes(archive_bytes)
        client.call.return_value = {"accepted": True}
        node = SimpleNamespace(is_local=False, node_id=key.node_id, binding=key.fact(), client=client)
        scheduler = ExecutionScheduler(board.service, node, live_registry=board.live_registry)
        snapshot, = store.dispatch_snapshots(key.node_id)
        observed = {**archive_view(row), **stop_view(row), "ledgerId": ledger.ledger_id, "requestSha256": digest}
        scheduler._archive(snapshot, key.fact(), observed)

        board_evidence = board.directory / "attempts" / key.task_id / key.attempt_id
        retained = board_evidence / "node-result"
        receipt_dir = attempt_root(board.directory, claim["task"]["spec"]["adapter"], key.task_id, key.attempt_id)
        self.assertEqual(native_path(retained / RECEIPT).read_bytes(), node_receipt)
        self.assertEqual(native_path(receipt_dir / RECEIPT).read_bytes(), node_receipt)
        self.assertNotIn(root.name, native_path(retained / "members.json").read_text())
        with store.db.read() as db:
            for table in ("attempts", "execution_issues", "service_issues", "harness_health", "events"):
                self.assertNotIn(root.name, repr([tuple(row) for row in db.execute(f"SELECT * FROM {table}")]))
        view = board.call("workflow_get", {"runId": key.task_id, "includeAudit": True})
        fixed = next(artifact["resultFile"] for artifact in view["artifacts"] if artifact["kind"] == "result")
        self.assertEqual(native_path(Path(fixed["path"])).read_bytes(), node_receipt)
        self.assertEqual(fixed["sha256"], sha256(node_receipt).hexdigest())
        self.assertEqual(view["audit"]["turns"][0]["turnResultPath"], str(board_evidence / "turn-output.json"))
        self._assert_public_surfaces(board, key, root.name)

    def test_isolated_checkout_archive_keeps_git_evidence_and_projects_all_private_roots(self):
        _, admitted, key, _, root, ledger, _ = self.remote_fixture()
        claim = admitted["claim"]
        state = ensure_private_dir(root / "boards" / key.board_id)
        files = ensure_private_dir(key.directory(root) / "files")
        source = self.workdir("portable-source")
        workspace._git(source, "init", "-q")
        workspace._git(source, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                       "commit", "-qm", "Base", "--allow-empty")
        original = workspace.prepare(self.directory, key.task_id, {
            "kind": "worktree", "cwd": str(source), "access": "write", "writeScope": ["."],
            "base": {"kind": "working-tree"}, "integrator": {"role": "host"},
        }, portable_target={"platform": "Linux", "arch": "aarch64"})
        client = Mock()
        client.call.return_value = {"commits": [], "cacheId": None}
        bundle = self.directory / "isolated-input.bundle"
        metadata = _bundle(client, key.fact(), original, bundle, {"projectLabel": "portable", "title": "Redaction fixture"})
        transfer = self.directory / "isolated-input.tar"
        with tarfile.open(transfer, "w") as archive:
            archive.add(bundle, arcname="workspace.bundle")
        with tarfile.open(transfer) as archive:
            materialized = _materialize(ManagedWorkspaces(root, ledger, dict), key, state, metadata, archive,
                                        archive.getmember("workspace.bundle"))
        checkout = Path(materialized["checkoutRoot"])
        bare = materialized["snapshot"]["repositoryPath"]
        (checkout / "output.txt").write_bytes(b"business data\n")
        reference = manifest_ref(materialized)
        turn_input = claim["turn"]["input"]
        turn_input.update(version=4, executionWorkspace=manifest_ref(original))
        claim["task"]["spec"]["cwd"] = str(checkout)
        fsync_json(files / "execution-input.json", {"claim": claim, "remote": True, "stateDir": str(state),
                                                   "executionWorkspace": reference})
        execution = Execution(claim, state, "", remote=True, node_workspace=reference, directory=files)
        evidence = ensure_private_dir(execution.evidence_directory)
        log = evidence / "execution.stdout.log"
        native_path(log).write_text(f"git cache {bare} checkout {checkout}\n")
        outcome = {"disposition": "completed", "summary": f"Edited {checkout / 'output.txt'} using {bare}",
                   "needed": None}

        def deliver(*_):
            output = workspace.seal(state, materialized, key.task_id, key.attempt_id, portable=True)
            seal = portable_seal(materialized, output, partial=False)
            with patch("hey_my_buddy.buddy.roles.run_execution.worker_delivery",
                       return_value=(outcome, {"directory": str(state)})):
                record = _worker_result(SimpleNamespace(native_identity=None),
                                        {"outputFile": str(evidence / "turn-output.json")},
                                        turn_input, "fixture prompt", redactor=execution.redactor)
            return execution.receipt(claim, {
                "status": "ok", "result": {"turn": record, "workspaceSeal": seal},
                "artifacts": [], "logPaths": {"stdout": "board/" + log.relative_to(state).as_posix()},
                "shutdownConfirmed": True, "terminationReason": "completed",
            }, files)

        with patch.object(execution, "_execute_guarded", side_effect=deliver):
            receipt = execution.execute()
        self.assertEqual(receipt["report"]["status"], "ok", receipt["report"])
        summary = receipt["report"]["result"]["turn"]["outcome"]["summary"]
        self.assertIn("." + checkout.anchor[-1] + "output.txt", summary)
        self.assertIn("<remote-repo>", summary)
        digest = sha256(b"portable test dispatch").hexdigest()
        ledger.dispatch(key, {"requestSha256": digest}, draining=Event())
        ledger.progress(key, {"identityConfirmed": True})
        archives = Archives(root, ledger)
        receipt_ref = receipt_reference(files)
        archives.submit(key, receipt_ref, [])
        row = ledger.get(key)
        destination = self.directory / "isolated-result.tar"
        with archives.open(key, row["archive_sha256"]) as raw:
            destination.write_bytes(raw.read())
        self.assertNotIn(root.name.encode(), destination.read_bytes())
        retained = self.workdir("isolated-result")
        unpack_execution_archive(destination, retained, binding=key.fact(), request_sha256=digest,
                                 receipt_sha256=receipt_ref["sha256"], archive_kind="normal", remote=True)
        self.assertEqual(native_path(retained / RECEIPT).read_bytes(), native_path(files / RECEIPT).read_bytes())
        projected = project_report(self.directory, original, key.fact(), retained, receipt["report"],
                                   original_commit=original["inputCommit"])
        self.assertEqual(projected["status"], "ok", projected)
        output = read_record_reference(self.directory, projected["result"]["workspaceSeal"])
        self.assertEqual(workspace._git(source, "show", output["commit"] + ":output.txt"), b"business data\n")

    def test_preflight_errors_and_cancelled_discovery_are_redacted_before_receipt(self):
        _, admitted, key, _, root, _, _ = self.remote_fixture()
        claim = admitted["claim"]
        state = root / "boards" / key.board_id
        discovery = {"status": "unavailable", "version": "9.0", "executable": str(root / "dsh"),
                     "command": [str(root / "dsh")],
                     "reason": {"code": "harness.working-directory-rejected", "params": {
                         "cwd": str(state), "systemReason": f"could not enter {state}"}}}
        for cancelled in (False, True):
            with self.subTest(cancelled=cancelled):
                directory = ensure_private_dir(key.directory(root) / str(cancelled))
                client = Mock()
                execution = Execution(claim, state, "", remote=True, directory=directory, client=client)
                control = Mock(cancel_view=None)
                execution.control = control

                def prepare(*args):
                    if cancelled:
                        control.cancel_view = {"stopInitiator": "console"}
                    return {"harness": discovery}

                client.call.side_effect = prepare
                receipt = execution.execute()
                self.assertEqual(receipt["report"]["status"], "cancelled" if cancelled else "failed")
                projected = receipt["report"]["result"]["harness"]
                self.assertEqual(projected["version"], "9.0")
                self.assertEqual(projected["reason"]["code"], "harness.remote-working-directory-rejected")
                self.assertNotIn(root.name, native_path(directory / RECEIPT).read_text())

        directory = ensure_private_dir(key.directory(root) / "os-failure")
        execution = Execution(claim, state, "", remote=True, directory=directory)
        execution._execute_guarded = Mock(side_effect=PermissionError(13, "Permission denied", str(root / "outside")))
        self.assertEqual(execution.execute()["report"]["error"], "execution failure: PermissionError: Permission denied")
        self.assertNotIn(root.name, native_path(directory / RECEIPT).read_text())

    def test_interrupted_archive_redacts_logs_without_rewriting_original_evidence(self):
        _, admitted, key, host, root, ledger, _ = self.remote_fixture()
        files = ensure_private_dir(key.directory(root) / "files")
        state = root / "boards" / key.board_id
        fsync_json(files / "execution-input.json", {"claim": admitted["claim"], "stateDir": str(state), "remote": True})
        evidence = ensure_private_dir(state / "attempts" / key.task_id / key.attempt_id)
        executable = root / "private-harness"
        fsync_json(files / "remote-harness-paths.json", [str(executable)])
        log = evidence / "execution.stderr.log"
        original = f"Stopped {executable} from {host}\\n".encode()
        native_path(log).write_bytes(original)
        ledger.dispatch(key, {"requestSha256": sha256(b"interrupt").hexdigest()}, draining=Event())
        archives = Archives(root, ledger)
        archives.observe_stop(key, "identity-absent", None)
        archives.finish_sealing(key)
        observed = ledger.get(key)
        self.assertEqual(observed["archive_kind"], "interrupted")
        with archives.open(key, observed["archive_sha256"]) as stream, tarfile.open(fileobj=stream) as archive:
            manifest = json.load(archive.extractfile("manifest.json"))
            receipt = json.load(archive.extractfile("receipt"))
            wire = receipt["report"]["logPaths"]["stderr"]
            member = next(member for member in manifest["files"] if member.get("source") == wire)
            archived = archive.extractfile(member["entry"]).read()
            self.assertIn(b"<remote-harness>", archived)
            self.assertNotIn(root.name.encode(), archived)
            self.assertEqual(member["sha256"], sha256(archived).hexdigest())
        self.assertEqual(native_path(log).read_bytes(), original)

    def test_inquiry_display_and_journal_redact_paths_without_changing_replay(self):
        _, admitted, key, _, root, _, _ = self.remote_fixture()
        claim = admitted["claim"]
        execution = Execution(claim, root / "boards" / key.board_id, "", remote=True)
        event = {"phase": "running", "eventSeq": 1, "toolName": str(root / "tool")}
        execution.hint(activity=event)
        self.assertEqual(execution._hints["activity"]["toolName"], f"<remote-node>{Path(root).anchor[-1]}tool")
        journal = root / "inquiry.results.jsonl"
        identity = {field: claim["turn"]["input"][field] for field in ("taskId", "attemptId", "generation", "turnId")}
        bridge = InquiryBridge(identity=identity, journal_path=str(journal), error_factory=BoardError,
                               event_metadata=lambda message: message, redactor=execution.redactor)
        bridge.attention.append({"operation": str(root / "blocked")})
        execution.redactor.add_node_root(root / "alternate")
        bridge.activity.append(event)
        self.assertNotIn(root.name, json.dumps(bridge.snapshot()))
        question_digest = sha256(b"question").hexdigest()
        bridge.entries["test"] = {"state": "delivered", "questionSha256": question_digest}
        answer = f"Found {root / 'result'}"
        reply = {"inquiryId": "test", "questionSha256": question_digest, "answer": answer}
        bridge.record_answer(reply, "tool-1")
        bridge.record_answer(reply, "tool-1")
        with self.assertRaises(BoardError) as conflict:
            bridge.record_answer(reply | {"answer": answer.replace(str(root), str(root / "alternate"))}, "tool-2")
        self.assertEqual(conflict.exception.code, "conflicting-inquiry-answer")
        record, = [json.loads(line) for line in journal.read_text().splitlines() if line]
        self.assertNotIn(root.name, record["answer"]["text"])
        self.assertEqual(record["answer"]["bytes"], len(record["answer"]["text"].encode()))

    def _assert_public_surfaces(self, board, key, marker):
        for operation in ("task_get", "task_result", "workflow_get"):
            params = {"runId": key.task_id}
            if operation == "workflow_get":
                params["includeAudit"] = True
            self.assertNotIn(marker, json.dumps(board.call(operation, params)))
        browser = Browser(board.call("console", {"action": "open"})["url"])
        for route in ("/api/console", f"/api/tasks/{key.task_id}",
                      f"/api/tasks/{key.task_id}/attempts/{key.attempt_id}/session"):
            status, _, raw = browser.get(route)
            self.assertEqual(status, 200, raw)
            self.assertNotIn(marker.encode(), raw)

    def test_historical_sealed_bytes_and_digests_stay_fixed(self):
        board, _, key, host, root, _, group = self.remote_fixture(settled=True)
        state = root / "boards" / key.board_id
        evidence = state / "attempts" / key.task_id / key.attempt_id
        view = board.call("workflow_get", {"runId": key.task_id})
        fixed = next(artifact["resultFile"] for artifact in view["artifacts"] if artifact["kind"] == "result")
        path = native_path(Path(fixed["path"]))
        receipt = json.loads(path.read_bytes())
        result = receipt["report"]["result"]
        result["turnResultPath"] = str(evidence / "turn-output.json")
        result["harness"] = {"version": "0.81.0", "executable": str(root / "dsh")}
        result["harnessAttempts"] = [{"retry": False, "harness": result["harness"]}]
        result["reason"] = {"code": "harness.working-directory-rejected", "params": {
            "cwd": str(host), "systemReason": f"denied by {state / 'policy'}"}}
        result["partialSealError"] = {"code": "FAIL", "message": f"unable to seal {state / 'output'}",
                                      "details": {"argv": [str(root)], "changedPaths": ["src/foo.py"]}}
        result["sessionRecordFailure"] = {"code": "session-record-write-failed", "params": {
            "category": "OSError", "message": str(evidence), "truncated": False}}
        receipt["report"]["error"] = f"execution failure: OSError({str(root)!r})"
        raw = json.dumps(receipt).encode()
        digest = sha256(raw).hexdigest()
        path.write_bytes(raw)
        with board.store.db.write() as db:
            db.execute("UPDATE workflow_artifacts SET record_sha256=? WHERE run_id=? AND kind='result'",
                       (digest, key.task_id))
            db.execute("UPDATE attempts SET result_json=? WHERE attempt_id=?",
                       (json.dumps(receipt["report"]), key.attempt_id))
        display = SessionRecord(session_record_path(board.directory, group, key.attempt_id), key.attempt_id)
        display.append(MessageChunk(session_update="agent_message_chunk",
                                    content=TextContent(text=f"{evidence} from {host}")))
        display.close()

        self._assert_public_surfaces(board, key, root.name)
        self._assert_public_surfaces(board, key, host.name)
        projected = board.call("task_result", {"runId": key.task_id})["result"]
        self.assertEqual(projected["reason"]["code"], "harness.remote-working-directory-rejected")
        self.assertNotIn("cwd", projected["reason"]["params"])
        self.assertEqual(projected["harnessAttempts"][0]["harness"]["version"], "0.81.0")
        self.assertEqual(path.read_bytes(), raw)
        with board.store.db.read() as db:
            self.assertEqual(db.execute("SELECT record_sha256 FROM workflow_artifacts WHERE run_id=? AND kind='result'",
                                        (key.task_id,)).fetchone()[0], digest)
            self.assertIn(root.name, db.execute("SELECT result_json FROM attempts WHERE attempt_id=?",
                                                (key.attempt_id,)).fetchone()[0])


if __name__ == "__main__":
    unittest.main()
