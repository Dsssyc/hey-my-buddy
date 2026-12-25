"""Real-Git scope recovery: failure evidence, compare-and-swap and resealing.

These tests drive the real ``hey_my_buddy.workspace`` module, real Git checkouts and the
real micro-task workflow transactions. Only the model process is absent: the scope
failure, its durable evidence, the conflict record, the restore/adopt/abandon
decision and the resealed handoff are all real. A failed site is never promoted
to an authorized baseline, and a mechanical resolution never needs a model turn.
"""
from __future__ import annotations
from hey_my_buddy.protocol.workspace_manifest import turn_manifest, record_reference, artifact_manifest
from admission import admit_board, admit_store

import json
import os
import subprocess
import unittest
from pathlib import Path
from unittest.mock import patch

from protocol.fixtures import native_turn
from blackboard.tasks.test_workflow_real import BUDDY, GIT_ENV, RealWorkspaceTestCase

from hey_my_buddy.blackboard.tasks import workflow as workflow_module
from hey_my_buddy.blackboard.store.schema_51_52 import upgrade as upgrade_to_schema_52
from hey_my_buddy.protocol.turn_output import SEALED_V2_TURN_OUTPUT_VERSION
from hey_my_buddy import workspace as workspace_module
from hey_my_buddy.errors import BoardError
from hey_my_buddy.paths import native_path


class ScopeRecoveryTestCase(RealWorkspaceTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.worker = "w-scope"
        self._previous_workspace = workflow_module._workspace_module
        workflow_module._workspace_module = workspace_module
        self.addCleanup(self._restore_workspace)

    def _restore_workspace(self) -> None:
        workflow_module._workspace_module = self._previous_workspace

    # -- micro-task helpers ----------------------------------------------------
    def register(self, board, worker_id=None):
        return None

    def micro_task_submit(self, board, *, request_id="scope-run", scope=("src",), kind="existing", cwd=None):
        cwd = str(cwd or self.repo)
        response = board.call("workflow_submit", {
            "cwd": cwd, "macroTaskId": "standalone", "title": request_id,
            "task": "scoped real workspace task",
            "buddy": "local / " + " / ".join(BUDDY.values()), "checkout": kind, "access": "write",
            "writeScope": list(scope), "inputs": [], "expectedSeconds": 1800,
        })
        return {**self.view(board, response["runId"]), **response}

    @staticmethod
    def resolution_record(board, resolved):
        with board.store.db.read() as connection:
            row = connection.execute(
                "SELECT * FROM workflow_artifacts WHERE artifact_id=?", (resolved["artifactId"],)
            ).fetchone()
        return artifact_manifest(board.directory, row)

    def historical_record_paths(self, manifest, task_id, attempt_id, basename):
        output_id = workspace_module._sha(workspace_module._json([task_id, attempt_id]))
        directory = self.directory / "workspaces" / manifest["workspaceId"] / "outputs" / output_id
        return directory, (directory / f"{basename}.json", directory / f"{basename}-pending.json")

    def claim(self, board, run_id, *, request_id="claim-1", nonce="n" * 16, worker_id=None):
        return admit_board(board, {'workerId': worker_id or self.worker, 'claimRequestId': request_id, 'nonce': nonce, 'runId': run_id})

    def scope_failure(self, board, claimed, *, native=None, worker_id=None):
        """The exact failed result a refused seal produces, with real evidence on disk.

        ``native`` selects the disposition of the attempt's own native turn record, so a
        scope-only failure can be checked to still carry its untouched outcome. The
        default carries no turn record at all, exactly like a genuine harness failure.
        """
        claim = claimed["claim"]
        attempt = claim["attempt"]
        seal_error = "WORKSPACE_SCOPE_VIOLATION: managed changes outside the declared write scope"
        result = {
            "status": "failed",
            "workspaceSealError": seal_error,
            "turnResultPath": "/tmp/turn-result.json",
        }
        if native is not None:
            result["processState"] = {"shutdownConfirmed": True}
            result["turn"] = self.turn_record(claim, disposition=native)
        return board.call('execution_result', {'attemptId': attempt['attemptId'], 'generation': attempt['generation'], 'nonce': 'n' * 16, 'status': 'failed', 'result': result, 'shutdownConfirmed': True, 'exitCode': 1, 'error': seal_error})

    def turn_record(self, claim, *, disposition="completed"):
        """A synthetic micro-task turn record in the current provenance format.

        The record passes the board's real import validator; no harness ran, so
        it is not real native verification (``protocol.fixtures.native_turn``).
        """
        outcome = {"disposition": disposition, "summary": "Tried the obvious fix.",
                   "needed": "Decide the scope." if disposition == "attention" else None}
        return native_turn.claim_record(claim, outcome=outcome)

    def finish_turn(self, board, claimed, seal, *, disposition="completed", worker_id=None):
        claim = claimed["claim"]
        attempt = claim["attempt"]
        return board.call('execution_result', {'attemptId': attempt['attemptId'], 'generation': attempt['generation'], 'nonce': 'n' * 16, 'status': 'ok', 'result': {'status': 'ok', 'processState': {'shutdownConfirmed': True}, 'turn': self.turn_record(claim, disposition=disposition), 'turnResultPath': '/tmp/turn-result.json', 'workspaceSeal': record_reference(self.directory, seal)}, 'shutdownConfirmed': True, 'exitCode': 0})

    def view(self, board, run_id, **extra):
        return board.call("workflow_get", {"runId": run_id, **extra})

    def resolve(self, board, view, conflict, action, *, paths=None, fingerprint=None, note=None, input=None):
        params = {
            "runId": view["runId"],
            "requestId": view["activeRequest"]["requestId"],
            "resolution": action,
            "observedFingerprint": fingerprint or conflict["observedFingerprint"],
        }
        if paths is not None:
            params["paths"] = paths
        if note is not None:
            params["note"] = note
        if input is not None:
            params["input"] = input
        reply = board.call("workflow_continue", params)
        return self.resolution_facts(board, view["runId"], conflict["conflictId"], params["requestId"], reply)

    def resolution_facts(self, board, run_id, conflict_id, request_id, reply):
        """Read the detailed facts from get and immutable records after a compact action reply."""
        self.assertFalse(set(reply) - {"runId", "state", "actions", "requestId",
                                       "nextRequestId", "artifactId", "turnId", "continuationId",
                                       "alreadyResponded", "resolutionState", "resolvedFingerprint", "executionTarget",
                                       "continuationBlocked", "unsettledRuns"})
        view = self.view(board, run_id)
        conflict = next(row for row in view["workspaceConflicts"] if row["conflictId"] == conflict_id)
        with board.store.db.read() as connection:
            request = connection.execute(
                "SELECT resolution_json FROM workflow_requests WHERE request_id=?", (request_id,)
            ).fetchone()
            row = (connection.execute("SELECT * FROM workflow_artifacts WHERE artifact_id=?",
                                      (conflict["artifactId"],)).fetchone() if conflict["artifactId"] else None)
        result = json.loads(request["resolution_json"])["result"]
        record = artifact_manifest(board.directory, row) if row is not None else None
        artifact_view = next((item for item in view["artifacts"]
                              if item["artifactId"] == conflict["artifactId"]), None)
        if record is not None and artifact_view is not None and "cumulativePatch" in artifact_view:
            record = {**record, "cumulativePatch": artifact_view["cumulativePatch"]}
        return {
            **view, **conflict, "state": view["state"], "reply": reply,
            "artifactId": conflict["artifactId"],
            "resolved": conflict["state"] != "open", "resolutionState": conflict["state"],
            "remainingPaths": conflict["conflictingPaths"], "artifact": record,
            "resolvedFingerprint": result["resolvedFingerprint"],
            "evidenceCommit": record.get("commit") if record else None,
            "diffPath": record.get("diffPath") if record else None,
            "changedPaths": record.get("changedPaths", []) if record else [],
            "adoptedPaths": record.get("adoptedPaths", []) if record else [],
            "delivered": view["state"] == "delivered", "delivery": conflict["delivery"],
            "nextBoundaryRequestId": reply.get("nextRequestId"),
        }

    def continue_run(self, board, view, *, input="continue from the resolved state", **extra):
        fresh = self.view(board, view["runId"])
        params = {"runId": view["runId"], "input": input, **extra}
        if not any(key in params for key in ("requestId", "artifactId", "turnId")):
            if fresh["activeRequest"]:
                params["requestId"] = fresh["activeRequest"]["requestId"]
            elif fresh["finalArtifactId"]:
                params["artifactId"] = fresh["finalArtifactId"]
            elif fixed := next((row for row in fresh["artifacts"] if row["kind"] in
                                ("output", "resolved-output", "partial-output") and
                                row["turnId"] == fresh["currentTurn"]["turnId"]), None):
                params["artifactId"] = fixed["artifactId"]
            else:
                params["turnId"] = fresh["currentTurn"]["turnId"]
        reply = board.call("workflow_continue", params)
        return {**self.view(board, view["runId"]), **reply}

    # -- scenarios -----------------------------------------------------------
    def scoped_failure(self, *, request_id="scope-run", scope=("src",), kind="existing", excluded_change=None):
        """One micro-task run whose seal refused tracked and untracked outside changes."""
        board = self.board()
        self.register(board)
        if excluded_change:
            (self.repo / excluded_change).write_text("Original excluded contents\n", encoding="utf-8")
        submitted = self.micro_task_submit(board, request_id=request_id, scope=scope, kind=kind)
        run_id = submitted["runId"]
        claimed = self.claim(board, run_id)
        self.assertIsNotNone(claimed["claim"], claimed)
        manifest = turn_manifest(self.directory, claimed["claim"]["turn"]["input"])
        checkout = Path(manifest["path"])
        (checkout / "src" / "feature.py").write_text("value = 2\n", encoding="utf-8", newline="\n")
        (checkout / "tracked.txt").write_text("outside the authorized scope\n", encoding="utf-8", newline="\n")
        (checkout / "outside.txt").write_text("untracked outside\n", encoding="utf-8", newline="\n")
        if excluded_change:
            (checkout / excluded_change).write_text("Changed excluded contents\n", encoding="utf-8")
        error = None
        try:
            workspace_module.seal(self.directory, manifest, run_id, claimed["claim"]["attempt"]["attemptId"])
        except BoardError as caught:
            error = caught
        self.assertIsNotNone(error, "the seal must refuse an out-of-scope change")
        self.assertEqual(error.code, "WORKSPACE_SCOPE_VIOLATION")
        self.scope_failure(board, claimed)
        return board, submitted, claimed, manifest, checkout

    def native_scope_failure(self, *, request_id="native-run", disposition="completed"):
        """A scope-only failure whose attempt still carries its native turn outcome."""
        board = self.board()
        self.register(board)
        submitted = self.micro_task_submit(board, request_id=request_id, scope=("src",))
        run_id = submitted["runId"]
        claimed = self.claim(board, run_id)
        manifest = turn_manifest(self.directory, claimed["claim"]["turn"]["input"])
        checkout = Path(manifest["path"])
        (checkout / "src" / "feature.py").write_text("value = 2\n", encoding="utf-8", newline="\n")
        (checkout / "tracked.txt").write_text("outside the authorized scope\n", encoding="utf-8", newline="\n")
        (checkout / "outside.txt").write_text("untracked outside\n", encoding="utf-8", newline="\n")
        with self.assertRaises(BoardError) as raised:
            workspace_module.seal(self.directory, manifest, run_id, claimed["claim"]["attempt"]["attemptId"])
        self.assertEqual(raised.exception.code, "WORKSPACE_SCOPE_VIOLATION")
        self.scope_failure(board, claimed, native=disposition)
        return board, submitted, claimed, manifest, checkout

    def ledger(self, board, run_id):
        """The durable identity counts and the failed result receipt of one run."""
        with board.store.db.read() as connection:
            attempt_id = connection.execute(
                "SELECT attempt_id FROM attempts WHERE task_id=? ORDER BY created_at DESC LIMIT 1",
                (run_id,),
            ).fetchone()["attempt_id"]
            receipt = connection.execute(
                "SELECT * FROM commands WHERE kind='execution.result' AND attempt_id=?", (attempt_id,)
            ).fetchone()
            return {
                "attempts": connection.execute(
                    "SELECT COUNT(*) FROM attempts WHERE task_id=?", (run_id,)).fetchone()[0],
                "turns": connection.execute(
                    "SELECT COUNT(*) FROM workflow_turns WHERE run_id=?", (run_id,)).fetchone()[0],
                "receipt": dict(receipt) if receipt is not None else None,
            }

    def verified_target(self, artifact, *, name="native-target"):
        """A real clone that actually received the resolved artifact's patch."""
        environment = {**os.environ, **GIT_ENV}
        target = self.directory / name
        subprocess.run(["git", "clone", "-q", str(self.repo), str(target)], env=environment, check=True)
        before = subprocess.run(
            ["git", "-C", str(target), "rev-parse", "HEAD"], env=environment, capture_output=True, text=True,
            check=True, encoding="utf-8",
        ).stdout.strip()
        subprocess.run(
            ["git", "-C", str(target), "apply", "--binary", artifact["diffPath"]], env=environment, check=True,
        )
        subprocess.run(["git", "-C", str(target), "add", "."], env=environment, check=True)
        subprocess.run(["git", "-C", str(target), "commit", "-qm", "integrate"], env=environment, check=True)
        return {"path": target, "before": before}

    def test_scope_failure_records_evidence_and_opens_a_host_attention(self):
        board, submitted, claimed, manifest, checkout = self.scoped_failure()
        run_id = submitted["runId"]
        view = self.view(board, run_id)
        self.assertEqual(view["state"], "awaiting-host")
        self.assertEqual(manifest["version"], 6)
        self.assertEqual(manifest["integrator"], {"role": "host"})
        self.assertEqual(view["activeRequest"]["reason"]["code"], "workspace-scope-violation")
        conflict = view["workspaceConflicts"][0]
        self.assertEqual(conflict["state"], "open")
        self.assertEqual(conflict["blockingPaths"], ["outside.txt", "tracked.txt"])
        self.assertEqual(conflict["attemptId"], claimed["claim"]["attempt"]["attemptId"])
        by_path = {entry["path"]: entry for entry in conflict["paths"]}
        self.assertIsNone(by_path["outside.txt"]["authorized"])
        self.assertEqual(by_path["tracked.txt"]["authorized"]["mode"], "100644")
        self.assertIn("sha256", by_path["tracked.txt"]["observed"])
        audit = self.view(board, run_id, includeAudit=True)
        request = [row for row in audit["audit"]["requests"] if row["state"] == "open"][0]
        self.assertIsNone(request["summary"])
        self.assertEqual(request["reason"], {"code": "workspace-scope-violation", "params": {
            "conflictIds": [conflict["conflictId"]]}})
        self.assertEqual(view["activeRequest"]["reason"], request["reason"])
        self.assertEqual(request["payload"], {})
        with board.store.db.read() as connection:
            stored = connection.execute("SELECT payload_json FROM workflow_requests WHERE request_id=?",
                                        (request["requestId"],)).fetchone()[0]
        self.assertEqual(request["payload"], json.loads(stored))
        # The failed turn keeps its honest receipt; nothing was sealed as output.
        with board.store.db.read() as connection:
            turn = connection.execute(
                "SELECT state FROM workflow_turns WHERE attempt_id=?", (claimed["claim"]["attempt"]["attemptId"],)
            ).fetchone()
            outputs = connection.execute(
                "SELECT COUNT(*) FROM workflow_artifacts WHERE run_id=? AND kind IN ('output','resolved-output')",
                (run_id,),
            ).fetchone()[0]
        self.assertEqual(turn["state"], "failed")
        self.assertEqual(outputs, 0)
        self.assertEqual((checkout / "outside.txt").read_text(encoding="utf-8"), "untracked outside\n")

    def test_continuation_never_absorbs_the_unauthorized_failed_site(self):
        board, submitted, claimed, manifest, checkout = self.scoped_failure()
        run_id = submitted["runId"]
        view = self.view(board, run_id)
        with self.assertRaises(BoardError) as raised:
            self.continue_run(board, view)
        self.assertEqual(raised.exception.code, "WORKSPACE_SCOPE_CONFLICT")
        attention = self.view(board, run_id)
        self.assertEqual(attention["state"], "awaiting-host")
        with board.store.db.read() as connection:
            continuation = connection.execute(
                "SELECT state, workspace_id FROM workflow_continuations WHERE run_id=? ORDER BY rowid DESC LIMIT 1",
                (run_id,),
            ).fetchone()
        self.assertIsNone(continuation)
        # The failure site is preserved exactly, not captured into a new baseline.
        self.assertEqual((checkout / "outside.txt").read_text(encoding="utf-8"), "untracked outside\n")
        self.assertEqual((checkout / "tracked.txt").read_text(encoding="utf-8"), "outside the authorized scope\n")
        self.assertEqual((checkout / "src" / "feature.py").read_text(encoding="utf-8"), "value = 2\n")

    def test_restore_preserves_legal_changes_and_reseals_without_a_model_turn(self):
        board, submitted, claimed, manifest, checkout = self.scoped_failure()
        run_id = submitted["runId"]
        view = self.view(board, run_id)
        conflict = view["workspaceConflicts"][0]
        resolved = self.resolve(board, view, conflict, "restore",
                                paths=["outside.txt", "tracked.txt"], note="restore the authorized state")
        self.assertTrue(resolved["resolved"])
        self.assertEqual(resolved["resolutionState"], "restored")
        self.assertEqual(resolved["resolvedPaths"], ["outside.txt", "tracked.txt"])
        self.assertIsNotNone(resolved["artifactId"])
        self.assertFalse((checkout / "outside.txt").exists())
        self.assertEqual((checkout / "tracked.txt").read_text(encoding="utf-8"), "base\n")
        self.assertEqual((checkout / "src" / "feature.py").read_text(encoding="utf-8"), "value = 2\n")
        record = resolved
        self.assertEqual(record["artifact"]["action"], "restore")
        self.assertEqual(record["changedPaths"], ["src/feature.py"])
        self.assertEqual(record["adoptedPaths"], [])
        self.assertEqual(resolved["workspaceConflicts"][0]["state"], "restored")
        self.assertEqual(resolved["workspaceConflicts"][0]["artifactId"], resolved["artifactId"])
        # The recorded resolution is the handoff of the next continuation.
        continued = self.continue_run(board, resolved)
        self.assertEqual(continued["state"], "executing")
        resumed = self.claim(board, run_id, request_id="claim-after-restore", nonce="m" * 16)
        self.assertIsNotNone(resumed["claim"], resumed)
        execution = turn_manifest(self.directory, resumed["claim"]["turn"]["input"])
        self.assertEqual(execution["baseCommit"], record["evidenceCommit"])
        self.assertEqual(execution["inputCommit"], record["evidenceCommit"])
        self.assertEqual(resumed["claim"]["turn"]["turnIndex"], 2)
        self.assertEqual((checkout / "src" / "feature.py").read_text(encoding="utf-8"), "value = 2\n")

    def test_full_resolution_and_input_share_one_response_and_next_turn(self):
        board, submitted, claimed, manifest, checkout = self.scoped_failure(request_id="combined-full")
        run_id = submitted["runId"]
        view = self.view(board, run_id)
        conflict = view["workspaceConflicts"][0]
        resolved = self.resolve(board, view, conflict, "restore", paths=["outside.txt", "tracked.txt"],
                                note="restore before the next turn", input="finish from the legal files")
        self.assertEqual(resolved["state"], "executing")
        self.assertEqual(resolved["reply"]["requestId"], view["activeRequest"]["requestId"])
        self.assertIn("continuationId", resolved["reply"])
        self.assertEqual(resolved["resolutionState"], "restored")
        self.assertFalse((checkout / "outside.txt").exists())
        self.assertEqual((checkout / "tracked.txt").read_text(encoding="utf-8"), "base\n")
        with board.store.db.read() as connection:
            continuations = connection.execute(
                "SELECT continuation_id, input_text FROM workflow_continuations WHERE run_id=?", (run_id,)
            ).fetchall()
        self.assertEqual(len(continuations), 1)
        self.assertEqual(continuations[0]["continuation_id"], resolved["reply"]["continuationId"])
        self.assertEqual(continuations[0]["input_text"], "finish from the legal files")
        resumed = self.claim(board, run_id, request_id="claim-combined", nonce="q" * 16)
        self.assertIsNotNone(resumed["claim"], resumed)
        execution = turn_manifest(self.directory, resumed["claim"]["turn"]["input"])
        self.assertEqual(execution["inputCommit"], resolved["evidenceCommit"])
        self.assertEqual(resumed["claim"]["turn"]["turnIndex"], 2)

    def test_partial_resolution_with_input_is_rejected_before_git_changes(self):
        board, submitted, claimed, manifest, checkout = self.scoped_failure(request_id="partial-input")
        run_id = submitted["runId"]
        view = self.view(board, run_id)
        conflict = view["workspaceConflicts"][0]
        site_before = self.state()
        with self.assertRaises(BoardError) as raised:
            self.resolve(board, view, conflict, "restore", paths=["outside.txt"],
                         note="one path", input="continue too soon")
        self.assertEqual(raised.exception.code, "INVALID_ARGUMENT")
        self.assertEqual(raised.exception.details["field"], "input")
        self.assertEqual(self.state(), site_before)
        self.assertEqual(self.view(board, run_id)["activeRequest"]["requestId"],
                         view["activeRequest"]["requestId"])
        with board.store.db.read() as connection:
            self.assertEqual(connection.execute(
                "SELECT COUNT(*) FROM workflow_continuations WHERE run_id=?", (run_id,)
            ).fetchone()[0], 0)
            self.assertEqual(connection.execute(
                "SELECT COUNT(*) FROM workflow_artifacts WHERE run_id=? AND kind='resolved-output'", (run_id,)
            ).fetchone()[0], 0)

    def test_preparation_failure_replays_combined_response_without_reapplying_resolution(self):
        board, submitted, claimed, manifest, checkout = self.scoped_failure(request_id="combined-prep-failure")
        run_id = submitted["runId"]
        view = self.view(board, run_id)
        conflict = view["workspaceConflicts"][0]
        original = self.resolve(board, view, conflict, "restore", paths=["outside.txt", "tracked.txt"],
                                note="restore once", input="continue once")
        directory, paths = self.historical_record_paths(
            manifest, run_id, claimed["claim"]["attempt"]["attemptId"], "resolve-restore")
        sealed_before = [native_path(path).read_bytes() for path in paths]
        with patch.object(workspace_module, "prepare", side_effect=BoardError(
                "WORKSPACE_PREPARE_FAILED", "injected continuation preparation failure")):
            blocked = self.claim(board, run_id, request_id="claim-prep-failed", nonce="p" * 16)
        self.assertIsNone(blocked["claim"], blocked)
        failed_view = self.view(board, run_id)
        self.assertEqual(failed_view["state"], "awaiting-host")
        self.assertEqual(failed_view["activeRequest"]["preparationError"]["code"], "WORKSPACE_PREPARE_FAILED")
        with patch.object(workspace_module, "resolve", side_effect=AssertionError("resolution repeated")):
            replay = self.resolve(board, view, conflict, "restore", paths=["outside.txt", "tracked.txt"],
                                  note="restore once", input="continue once")
        self.assertTrue(replay["reply"]["alreadyResponded"])
        self.assertEqual(replay["reply"]["continuationId"], original["reply"]["continuationId"])
        self.assertEqual([native_path(path).read_bytes() for path in paths], sealed_before)
        with board.store.db.read() as connection:
            self.assertEqual(connection.execute(
                "SELECT COUNT(*) FROM workflow_continuations WHERE run_id=?", (run_id,)
            ).fetchone()[0], 1)
            self.assertEqual(connection.execute(
                "SELECT COUNT(*) FROM workflow_turns WHERE run_id=?", (run_id,)
            ).fetchone()[0], 1)

    def test_thousand_scope_paths_are_stored_and_restored_through_the_board(self):
        docs = self.repo / "docs"
        docs.mkdir(exist_ok=True)
        paths = [f"docs/outside-{number:04d}.txt" for number in range(1000)]
        for path in paths:
            (self.repo / path).write_text("authorized\n", encoding="utf-8", newline="\n")
        self.git("add", ".")
        self.git("commit", "-qm", "large scope baseline")
        board = self.board()
        submitted = self.micro_task_submit(board, request_id="thousand-scope-paths", scope=("src",))
        claimed = self.claim(board, submitted["runId"])
        manifest = turn_manifest(self.directory, claimed["claim"]["turn"]["input"])
        checkout = Path(manifest["path"])
        for path in paths:
            (checkout / path).write_text("outside scope\n", encoding="utf-8", newline="\n")
        with self.assertRaises(BoardError):
            workspace_module.seal(self.directory, manifest, submitted["runId"],
                                  claimed["claim"]["attempt"]["attemptId"])
        self.scope_failure(board, claimed)
        view = self.view(board, submitted["runId"])
        conflict = view["workspaceConflicts"][0]
        self.assertEqual(conflict["blockingPathsCount"], len(paths))
        with board.store.db.read() as connection:
            raw = connection.execute("SELECT evidence_json FROM workflow_workspace_conflicts WHERE conflict_id=?",
                                     (conflict["conflictId"],)).fetchone()[0]
        self.assertEqual(json.loads(raw)["blockingPaths"], paths)
        restored = self.resolve(board, view, conflict, "restore")
        self.assertTrue(restored["resolved"])
        self.assertEqual(restored["resolvedPathsCount"], len(paths))
        self.assertEqual(restored["resolvedPaths"], paths[:32])
        for path in paths:
            self.assertEqual((checkout / path).read_text(encoding="utf-8"), "authorized\n")
        with board.store.db.read() as connection:
            raw = connection.execute("SELECT resolved_paths_json FROM workflow_workspace_conflicts WHERE conflict_id=?",
                                     (conflict["conflictId"],)).fetchone()[0]
        self.assertEqual(json.loads(raw), paths)

    def test_restore_compare_and_swap_preserves_a_later_change(self):
        board, submitted, claimed, manifest, checkout = self.scoped_failure()
        run_id = submitted["runId"]
        view = self.view(board, run_id)
        conflict = view["workspaceConflicts"][0]
        (checkout / "tracked.txt").write_text("changed after the failure\n", encoding="utf-8", newline="\n")
        before = self.state()
        # The Host re-observes the changed site; the compare-and-swap then refuses
        # only the path that moved and preserves everything else.
        current_fingerprint = workspace_module._observe(checkout, [], state_dir=self.directory)["fingerprint"]
        with self.assertRaises(BoardError) as raised:
            self.resolve(board, view, conflict, "restore", paths=["outside.txt", "tracked.txt"],
                         fingerprint=current_fingerprint)
        self.assertEqual(raised.exception.code, "WORKSPACE_CONFLICT")
        self.assertEqual(raised.exception.details["conflictingPaths"], ["tracked.txt"])
        # Nothing was partially applied: the later change and the whole site survive.
        self.assertEqual((checkout / "tracked.txt").read_text(encoding="utf-8"), "changed after the failure\n")
        self.assertEqual((checkout / "outside.txt").read_text(encoding="utf-8"), "untracked outside\n")
        self.assertEqual(self.state(), before)
        current = self.view(board, run_id)
        self.assertEqual(current["workspaceConflicts"][0]["state"], "open")
        # A stale Host observation is refused before any file is touched.
        with self.assertRaises(BoardError) as raised:
            self.resolve(board, view, conflict, "restore", paths=["tracked.txt"], fingerprint="0" * 64)
        self.assertEqual(raised.exception.code, "WORKSPACE_CHANGED")

    def test_restore_is_idempotent_and_the_failed_receipt_is_unchanged(self):
        board, submitted, claimed, manifest, checkout = self.scoped_failure()
        run_id = submitted["runId"]
        view = self.view(board, run_id)
        conflict = view["workspaceConflicts"][0]
        first = self.resolve(board, view, conflict, "restore", paths=["outside.txt", "tracked.txt"],
                             note="restore once")
        # The same decision replays through the durable conflict record.
        replay = self.resolve(board, view, conflict, "restore", paths=["outside.txt", "tracked.txt"],
                              note="restore once")
        self.assertTrue(replay["reply"]["alreadyResponded"])
        self.assertEqual(replay["artifactId"], first["artifactId"])
        with board.store.db.read() as connection:
            attempt_id = claimed["claim"]["attempt"]["attemptId"]
            turn = connection.execute("SELECT state FROM workflow_turns WHERE attempt_id=?", (attempt_id,)).fetchone()
            artifact = connection.execute(
                "SELECT * FROM workflow_artifacts WHERE attempt_id=? AND kind IN ('output','resolved-output')",
                (attempt_id,),
            ).fetchone()
            receipts = connection.execute(
                "SELECT kind, request_hash FROM commands WHERE attempt_id=?", (attempt_id,)
            ).fetchall()
        self.assertEqual(turn["state"], "failed")
        self.assertIsNone(board.call("workflow_get", {"runId": run_id})["currentTurn"]["disposition"])
        self.assertEqual(artifact["kind"], "resolved-output")
        self.assertEqual(artifact_manifest(self.directory, artifact)["action"], "restore")

    def test_partial_restore_reports_the_remaining_paths(self):
        board, submitted, claimed, manifest, checkout = self.scoped_failure()
        run_id = submitted["runId"]
        view = self.view(board, run_id)
        conflict = view["workspaceConflicts"][0]
        partial = self.resolve(board, view, conflict, "restore", paths=["outside.txt"], note="restore one path")
        self.assertFalse(partial["resolved"])
        self.assertEqual(partial["resolutionState"], "open")
        self.assertIsNone(partial["artifactId"])
        self.assertIsNone(partial["artifact"])
        self.assertEqual(partial["resolvedPaths"], ["outside.txt"])
        self.assertEqual(partial["remainingPaths"], ["tracked.txt"])
        self.assertFalse((checkout / "outside.txt").exists())
        self.assertEqual((checkout / "tracked.txt").read_text(encoding="utf-8"), "outside the authorized scope\n")
        current = self.view(board, run_id)
        self.assertEqual(current["workspaceConflicts"][0]["state"], "open")
        self.assertEqual(current["workspaceConflicts"][0]["resolvedPaths"], ["outside.txt"])
        self.assertEqual(current["workspaceConflicts"][0]["observedFingerprint"], partial["resolvedFingerprint"])
        self.assertNotEqual(current["activeRequest"]["requestId"], view["activeRequest"]["requestId"])
        with self.assertRaises(BoardError) as raised:
            self.resolve(board, view, conflict, "abandon", note="cannot change the earlier response")
        self.assertEqual(raised.exception.code, "CONFLICT")
        completed = self.resolve(board, current, current["workspaceConflicts"][0], "restore",
                                 paths=["tracked.txt"], note="restore the rest")
        self.assertTrue(completed["resolved"])
        self.assertEqual(completed["resolutionState"], "restored")
        self.assertEqual((checkout / "tracked.txt").read_text(encoding="utf-8"), "base\n")
        self.assertEqual((checkout / "src" / "feature.py").read_text(encoding="utf-8"), "value = 2\n")

    def test_adopt_binds_the_exact_recorded_site(self):
        board, submitted, claimed, manifest, checkout = self.scoped_failure()
        run_id = submitted["runId"]
        view = self.view(board, run_id)
        conflict = view["workspaceConflicts"][0]
        with self.assertRaises(BoardError) as raised:
            self.resolve(board, view, conflict, "adopt")
        self.assertEqual(raised.exception.code, "INVALID_ARGUMENT")
        with self.assertRaises(BoardError) as raised:
            self.resolve(board, view, conflict, "adopt", paths=["outside.txt"], note="partial adoption")
        self.assertEqual(raised.exception.code, "INVALID_ARGUMENT")
        adopted = self.resolve(board, view, conflict, "adopt", note="the Host accepts these files")
        self.assertTrue(adopted["resolved"])
        self.assertEqual(adopted["resolutionState"], "adopted")
        self.assertEqual(adopted["adoptedPaths"], ["outside.txt", "tracked.txt"])
        self.assertEqual(adopted["artifact"]["action"], "adopt")
        self.assertEqual(adopted["artifact"]["changedPaths"], ["outside.txt", "src/feature.py", "tracked.txt"])
        continued = self.continue_run(board, adopted)
        self.assertEqual(continued["state"], "executing")
        resumed = self.claim(board, run_id, request_id="claim-adopted", nonce="k" * 16)
        execution = turn_manifest(self.directory, resumed["claim"]["turn"]["input"])
        self.assertEqual(execution["baseCommit"], adopted["evidenceCommit"])
        context = resumed["claim"]["turn"]["input"]["context"]
        self.assertEqual(context["latestHandoff"]["artifactId"], adopted["artifactId"])
        self.assertEqual(context["latestHandoff"]["kind"], "resolved-output")
        self.assertEqual(workspace_module.execution_selection(execution), {
            "kind": "seal", "seal": {"artifactId": adopted["artifactId"],
                                      "snapshotSha256": context["latestHandoff"]["snapshotSha256"]}})
        self.assertEqual((checkout / "outside.txt").read_text(encoding="utf-8"), "untracked outside\n")
        self.assertEqual((checkout / "tracked.txt").read_text(encoding="utf-8"), "outside the authorized scope\n")

    def test_abandon_preserves_the_site_and_returns_the_authorized_input(self):
        board, submitted, claimed, manifest, checkout = self.scoped_failure()
        run_id = submitted["runId"]
        view = self.view(board, run_id)
        conflict = view["workspaceConflicts"][0]
        abandoned = self.resolve(board, view, conflict, "abandon", note="discard this failed round")
        self.assertTrue(abandoned["resolved"])
        self.assertEqual(abandoned["resolutionState"], "abandoned")
        self.assertEqual(abandoned["artifact"]["kind"], "abandoned-site")
        self.assertFalse((checkout / "outside.txt").exists())
        self.assertEqual((checkout / "tracked.txt").read_text(encoding="utf-8"), "base\n")
        self.assertEqual((checkout / "src" / "feature.py").read_text(encoding="utf-8"), "value = 1\n")
        patch = native_path(Path(abandoned["diffPath"])).read_text(encoding="utf-8")
        self.assertIn("outside.txt", patch)
        self.assertIn("value = 2", patch)
        continued = self.continue_run(board, abandoned)
        self.assertEqual(continued["state"], "executing")
        resumed = self.claim(board, run_id, request_id="claim-abandoned", nonce="j" * 16)
        self.assertIsNotNone(resumed["claim"], resumed)
        execution = turn_manifest(self.directory, resumed["claim"]["turn"]["input"])
        self.assertEqual(execution["manifestSha256"], manifest["manifestSha256"])
        self.assertEqual((checkout / "src" / "feature.py").read_text(encoding="utf-8"), "value = 1\n")

    def test_abandon_with_excluded_changes_blocks_continuation_and_replays(self):
        board, submitted, _, _, _ = self.scoped_failure(excluded_change="local-cache.txt")
        view = self.view(board, submitted["runId"])
        conflict = view["workspaceConflicts"][0]
        answer = {"note": "Preserve the changed excluded file", "input": "Resume after the site is clear"}
        first = self.resolve(board, view, conflict, "abandon", **answer)
        self.assertEqual(first["resolutionState"], "abandoned")
        self.assertTrue(first["resolved"])
        self.assertEqual(first["remainingPaths"], ["local-cache.txt"])
        self.assertIsNone(first["activeRequest"])
        self.assertEqual(first["reply"]["actions"], ["continue", "cancel", "get"])
        self.assertEqual(first["reply"]["turnId"], view["currentTurn"]["turnId"])
        self.assertIsNotNone(first["artifactId"])
        self.assertTrue(first["reply"]["continuationBlocked"])
        self.assertNotIn("continuationId", first["reply"])
        head = board.store.head()
        replay = self.resolve(board, view, conflict, "abandon", **answer)
        self.assertEqual(replay["reply"], {**first["reply"], "alreadyResponded": True})
        with self.assertRaises(BoardError) as refused:
            self.resolve(board, view, conflict, "abandon", **{**answer, "input": "Use another plan"})
        self.assertEqual(refused.exception.code, "CONFLICT")
        self.assertEqual(board.store.head(), head)
        with board.store.db.read() as connection:
            self.assertEqual(connection.execute(
                "SELECT COUNT(*) FROM workflow_continuations WHERE run_id=?", (submitted["runId"],)
            ).fetchone()[0], 0)

    def test_continue_after_abandon_refreshes_changed_excluded_entries(self):
        board, submitted, _, before, checkout = self.scoped_failure(excluded_change="local-cache.txt")
        run_id = submitted["runId"]
        view = self.view(board, run_id)
        abandoned = self.resolve(board, view, view["workspaceConflicts"][0], "abandon",
                                 note="Discard the failed turn")
        self.assertEqual(abandoned["remainingPaths"], ["local-cache.txt"])
        self.assertFalse((checkout / "local-cache.txt").exists())
        self.continue_run(board, abandoned, turnId=view["currentTurn"]["turnId"])
        resumed = self.claim(board, run_id, request_id="resume-abandoned")
        self.assertIsNotNone(resumed["claim"], resumed)
        after = turn_manifest(self.directory, resumed["claim"]["turn"]["input"])
        self.assertNotEqual(after["manifestSha256"], before["manifestSha256"])
        self.assertEqual(after["snapshot"]["excludedEntries"], {})
        self.assertEqual(after["inputTree"], before["inputTree"])
        sealed = workspace_module.seal(self.directory, after, run_id, resumed["claim"]["attempt"]["attemptId"])
        self.finish_turn(board, resumed, sealed)
        self.assertEqual(self.view(board, run_id)["state"], "delivered")

    def managed_failure_with_deleted_exclusion(self, suffix=""):
        board = self.board()
        submitted = self.micro_task_submit(board, request_id=f"scope-run{suffix}", kind="worktree")
        run_id = submitted["runId"]
        first = self.claim(board, run_id, request_id=f"claim-first{suffix}")
        manifest = turn_manifest(self.directory, first["claim"]["turn"]["input"])
        checkout = Path(manifest["path"])
        sealed = workspace_module.seal(self.directory, manifest, run_id, first["claim"]["attempt"]["attemptId"])
        self.finish_turn(board, first, sealed, disposition="attention")
        # The Host adds local files after Turn 1. They are excluded from Turn 2's
        # input tree, but their fingerprints are recorded when it is prepared.
        for name in ("local-cache.txt", "kept-cache.txt"):
            (checkout / name).write_text("Local cache\n", encoding="utf-8")
        self.continue_run(board, submitted)
        second = self.claim(board, run_id, request_id=f"claim-second{suffix}")
        self.assertIsNotNone(second["claim"], second)
        manifest = turn_manifest(self.directory, second["claim"]["turn"]["input"])
        self.assertEqual(sorted(manifest["snapshot"]["excludedEntries"]), ["kept-cache.txt", "local-cache.txt"])
        (checkout / "local-cache.txt").unlink()
        (checkout / "outside.txt").write_text("Unapproved change\n", encoding="utf-8")
        attempt_id = second["claim"]["attempt"]["attemptId"]
        with self.assertRaises(BoardError) as refused:
            workspace_module.seal(self.directory, manifest, run_id, attempt_id)
        self.assertEqual(refused.exception.code, "WORKSPACE_SCOPE_VIOLATION")
        self.scope_failure(board, second)
        return board, self.view(board, run_id), manifest, checkout, attempt_id

    def test_conclude_and_resume_reclamation_after_abandon_with_deleted_exclusion(self):
        board, view, _, checkout, _ = self.managed_failure_with_deleted_exclusion()
        run_id = view["runId"]
        abandoned = self.resolve(board, view, view["workspaceConflicts"][0], "abandon",
                                 note="Discard the failed turn")
        self.assertTrue(abandoned["resolved"])
        self.assertEqual(abandoned["remainingPaths"], ["local-cache.txt"])

        def interrupt_removal(*args, **kwargs):
            (checkout / "kept-cache.txt").unlink()
            raise BoardError("WORKSPACE_IO_ERROR", "Interrupted during checkout removal")

        # Conclude starts normal reclamation. The surviving checkout on resume
        # has a new fingerprint and needs the full sealed-tree comparison.
        with patch.object(workspace_module, "cleanup_remove", side_effect=interrupt_removal):
            concluded = board.call("workflow_cancel", {"runId": run_id, "note": "End the stopped run"})
        self.assertEqual(concluded["state"], "cancelled")
        self.assertEqual(concluded["reclaim"]["reasons"], ["WORKSPACE_IO_ERROR"])
        concluded = self.view(board, run_id)
        self.assertEqual(concluded["cleanup"]["state"], "applying")
        partial = self.resolution_record(board, concluded["cancellation"])
        self.assertEqual(partial["snapshot"]["excludedChangedPaths"], ["local-cache.txt"])
        self.assertTrue(board.store.workflow._reclaim_checkout(run_id=run_id)["removed"])
        self.assertEqual(self.view(board, run_id)["cleanup"]["state"], "applied")
        self.assertFalse(checkout.exists())

    def test_conclude_after_abandon_refuses_new_out_of_scope_edits(self):
        for index, name in enumerate(("outside.txt", "local-cache.txt", "kept-cache.txt")):
            with self.subTest(path=name):
                board, view, _, checkout, _ = self.managed_failure_with_deleted_exclusion(f"-edit-{index}")
                self.resolve(board, view, view["workspaceConflicts"][0], "abandon", note="Discard the failed turn")
                path = checkout / name
                path.write_text("New unapproved edit\n", encoding="utf-8")
                with self.assertRaises(BoardError) as refused:
                    board.call("workflow_cancel", {"runId": view["runId"], "note": "End the stopped run"})
                self.assertEqual(refused.exception.code, "WORKSPACE_SCOPE_VIOLATION")
                self.assertEqual(refused.exception.details["paths"], [name])
                self.assertTrue(refused.exception.details.get("requestId"))
                self.assertTrue(refused.exception.details.get("conflictIds"))
                opened = self.view(board, view["runId"])
                self.assertEqual(opened["state"], "awaiting-host")
                self.assertEqual(opened["activeRequest"]["requestId"], refused.exception.details["requestId"])

    def test_abandon_settles_previous_open_conflict_with_pinned_abandoned_site(self):
        board, view, manifest, checkout, attempt_id = self.managed_failure_with_deleted_exclusion()
        run_id = view["runId"]
        conflict = view["workspaceConflicts"][0]
        resolution_result = workspace_module._resolution_result

        def previous_abandon(action, state, artifact, resolved, preserved, remaining, observed, after):
            if action == "abandon" and remaining:
                state = "open"
            return resolution_result(action, state, artifact, resolved, preserved, remaining, observed, after)

        with patch.object(workspace_module, "_resolution_result", side_effect=previous_abandon):
            stuck = self.resolve(board, view, conflict, "abandon", note="Preserve the failed site")
        self.assertEqual(stuck["resolutionState"], "open")
        self.assertNotEqual(stuck["resolvedFingerprint"], conflict["observedFingerprint"])
        _, paths = self.historical_record_paths(manifest, run_id, attempt_id, "abandoned")
        before = [native_path(path).read_bytes() for path in paths]
        shifted = self.view(board, run_id)
        restored = self.resolve(board, shifted, shifted["workspaceConflicts"][0], "restore", paths=["local-cache.txt"])
        self.assertEqual(restored["resolutionState"], "open")
        self.assertEqual(restored["resolvedFingerprint"], stuck["resolvedFingerprint"])
        self.assertEqual(restored["remainingPaths"], ["local-cache.txt"])
        fresh = self.view(board, run_id)
        settled = self.resolve(board, fresh, fresh["workspaceConflicts"][0], "abandon", note="Settle the remaining site")
        self.assertEqual(settled["resolutionState"], "abandoned")
        self.assertEqual(settled["artifactId"], stuck["artifactId"])
        self.assertEqual(settled["remainingPaths"], ["local-cache.txt"])
        self.assertEqual([native_path(path).read_bytes() for path in paths], before)
        concluded = board.call("workflow_cancel", {"runId": run_id, "note": "End the recovered run"})
        self.assertEqual(concluded["state"], "cancelled")
        self.assertTrue(concluded["reclaim"]["removed"], concluded)
        self.assertFalse(checkout.exists())

    def test_historical_resolution_replays_without_rewriting_sealed_bytes(self):
        board, submitted, claimed, manifest, checkout = self.scoped_failure(request_id="historical-adopt")
        run_id = submitted["runId"]
        view = self.view(board, run_id)
        conflict = view["workspaceConflicts"][0]
        adopted = self.resolve(board, view, conflict, "adopt", note="reviewed failed site")
        current = self.resolution_record(board, adopted)
        attempt_id = claimed["claim"]["attempt"]["attemptId"]
        directory, paths = self.historical_record_paths(manifest, run_id, attempt_id, "resolve-adopt")
        repository = Path(manifest["snapshot"]["repositoryPath"])
        with self.assertRaises(BoardError) as mislabeled:
            workspace_module.verify_sealed_output(manifest, manifest, dict(current, version=2))
        self.assertEqual(mislabeled.exception.code, "WORKSPACE_CONFLICT")
        self.assertEqual(current["version"], 4)
        self.assertEqual(current["actor"], {"role": "host"})
        for version in (1, 2, 3):
            with self.subTest(version=version):
                historical = dict(current, version=version)
                if version < 3:
                    historical["reason"] = historical.pop("note")
                if version == 1:
                    historical["actor"] = "host:host-1"
                else:
                    historical["actor"] = {"role": "host", "id": "host-1"}
                original = workspace_module._json(historical)
                for path in paths:
                    native_path(path).write_bytes(original)
                replay = workspace_module._resolution_record(
                    checkout, manifest, repository, directory, None, task_id=run_id, attempt_id=attempt_id,
                    action="adopt", actor={"role": "host"}, note="later call",
                    conflict_fingerprint=conflict["observedFingerprint"], state_dir=self.directory)
                self.assertEqual(replay, historical)
                self.assertEqual([native_path(path).read_bytes() for path in paths], [original, original])
                self.assertIn("outside.txt", workspace_module.verify_sealed_output(
                    manifest, manifest, replay)["changedPaths"])

    def test_historical_abandoned_site_replays_without_rewriting_sealed_bytes(self):
        board, submitted, claimed, manifest, checkout = self.scoped_failure(request_id="historical-abandon")
        run_id = submitted["runId"]
        view = self.view(board, run_id)
        conflict = view["workspaceConflicts"][0]
        abandoned = self.resolve(board, view, conflict, "abandon", note="preserve failed site")
        current = self.resolution_record(board, abandoned)
        attempt_id = claimed["claim"]["attempt"]["attemptId"]
        directory, paths = self.historical_record_paths(manifest, run_id, attempt_id, "abandoned")
        repository = Path(manifest["snapshot"]["repositoryPath"])
        self.assertEqual(current["version"], 4)
        self.assertEqual(current["actor"], {"role": "host"})
        for version in (1, 2, 3):
            with self.subTest(version=version):
                historical = dict(current, version=version)
                if version < 3:
                    historical["reason"] = historical.pop("note")
                if version == 1:
                    historical["actor"] = "host:host-1"
                else:
                    historical["actor"] = {"role": "host", "id": "host-1"}
                original = workspace_module._json(historical)
                for path in paths:
                    native_path(path).write_bytes(original)
                replay = workspace_module._abandoned_record(
                    checkout, manifest, repository, directory, None, task_id=run_id, attempt_id=attempt_id,
                    actor={"role": "host"}, note="later call",
                    conflict_fingerprint=conflict["observedFingerprint"], state_dir=self.directory)
                self.assertEqual(replay, historical)
                self.assertEqual([native_path(path).read_bytes() for path in paths], [original, original])

    def test_scope_amendment_is_versioned_and_fenced_by_an_active_attempt(self):
        board = self.board()
        self.register(board)
        submitted = self.micro_task_submit(board, request_id="amend-run", scope=("src",))
        run_id = submitted["runId"]
        first = self.claim(board, run_id, request_id="claim-amend-first")
        manifest = turn_manifest(self.directory, first["claim"]["turn"]["input"])
        active = self.view(board, run_id)
        with self.assertRaises(BoardError) as raised:
            self.continue_run(board, active, turnId=active["currentTurn"]["turnId"],
                              writeScope=[".", "docs"], note="retroactive")
        self.assertIn(raised.exception.code, ("CONFLICT", "SHUTDOWN_UNCONFIRMED"))
        self.assertEqual(self.view(board, run_id)["scope"]["scopeVersion"], 1)
        seal = workspace_module.seal(self.directory, manifest, run_id, first["claim"]["attempt"]["attemptId"])
        self.finish_turn(board, first, seal)
        delivered = self.view(board, run_id)
        self.assertEqual(delivered["state"], "delivered")
        amended = self.continue_run(board, delivered, writeScope=["docs", "src"],
                                    note="the next stage may touch docs")
        self.assertEqual(amended["scope"]["scopeVersion"], 2)
        self.assertEqual(amended["scope"]["writeScope"], ["docs", "src"])
        with board.store.db.read() as connection:
            versions = connection.execute(
                "SELECT scope_version, write_scope_json, stopped_evidence_json FROM workflow_scope_versions"
                " WHERE run_id=? ORDER BY scope_version",
                (run_id,),
            ).fetchall()
        self.assertEqual([row["scope_version"] for row in versions], [1, 2])
        self.assertEqual(json.loads(versions[0]["write_scope_json"]), ["src"])
        self.assertEqual(json.loads(versions[1]["stopped_evidence_json"])["selfConfirmed"], True)
        with self.assertRaises(BoardError) as raised:
            self.continue_run(board, delivered, artifactId=delivered["finalArtifactId"],
                              writeScope=["."], note="try to answer the old artifact differently")
        self.assertEqual(raised.exception.code, "CONFLICT")

    def test_amended_scope_applies_only_to_the_next_prepared_stage(self):
        board = self.board()
        self.register(board)
        submitted = self.micro_task_submit(board, request_id="amend-stage", scope=("src",))
        run_id = submitted["runId"]
        first = self.claim(board, run_id, request_id="claim-first")
        manifest = turn_manifest(self.directory, first["claim"]["turn"]["input"])
        self.assertEqual(manifest["writeScope"], ["src"])
        checkout = Path(manifest["path"])
        (checkout / "src" / "feature.py").write_text("value = 2\n", encoding="utf-8", newline="\n")
        seal = workspace_module.seal(self.directory, manifest, run_id, first["claim"]["attempt"]["attemptId"])
        self.finish_turn(board, first, seal)
        view = self.view(board, run_id)
        self.assertEqual(view["state"], "delivered")
        amended = self.continue_run(board, view, writeScope=["docs", "src"],
                                    note="the next stage may touch docs")
        self.assertEqual(amended["scope"]["scopeVersion"], 2)
        resumed = self.claim(board, run_id, request_id="claim-amended", nonce="d" * 16)
        self.assertIsNotNone(resumed["claim"], resumed)
        execution = turn_manifest(self.directory, resumed["claim"]["turn"]["input"])
        self.assertEqual(execution["writeScope"], ["docs", "src"])
        self.assertEqual(execution["baseCommit"], seal["commit"])
        # The earlier turn input keeps its original scope; only the new stage moved.
        with board.store.db.read() as connection:
            original = connection.execute(
                "SELECT input_json FROM workflow_turns WHERE attempt_id=?", (first["claim"]["attempt"]["attemptId"],)
            ).fetchone()
        self.assertEqual(turn_manifest(self.directory, json.loads(original["input_json"]))["writeScope"], ["src"])

    # -- Host-resolution delivery of a scope-only failure ---------------------
    def test_native_scope_only_failure_is_delivered_by_a_full_restore(self):
        board, submitted, claimed, manifest, checkout = self.native_scope_failure()
        run_id = submitted["runId"]
        attempt_id = claimed["claim"]["attempt"]["attemptId"]
        turn_id = claimed["claim"]["turn"]["turnId"]
        before = self.ledger(board, run_id)
        view = self.view(board, run_id)
        conflict = view["workspaceConflicts"][0]
        resolved = self.resolve(board, view, conflict, "restore", paths=["outside.txt", "tracked.txt"],
                                note="only the refused seal failed")
        self.assertTrue(resolved["delivered"])
        self.assertEqual(resolved["state"], "delivered")
        self.assertEqual(resolved["finalAttemptId"], attempt_id)
        self.assertEqual(resolved["finalArtifactId"], resolved["artifactId"])
        self.assertEqual(resolved["action"], "restore")
        self.assertEqual(resolved["integrationSource"]["kind"], "patch")
        self.assertEqual(resolved["workspaceConflicts"][0]["turnId"], turn_id)
        self.assertEqual(set(resolved["delivery"]), {"resolvedFingerprint", "deliveredAt"})
        record = self.resolution_record(board, resolved)
        self.assertEqual(record["version"], 4)
        self.assertEqual(record["actor"], {"role": "host"})
        self.assertEqual(record["note"], "only the refused seal failed")
        self.assertNotIn("reason", record)
        cumulative = resolved["artifact"]["cumulativePatch"]
        self.assertEqual(cumulative["baseCommit"], submitted["workspace"]["inputCommit"])
        self.assertNotIn("outputCommit", cumulative)
        self.assertEqual(cumulative["changedPaths"], ["src/feature.py"])
        self.assertTrue(native_path(Path(cumulative["path"])).is_file())
        self.assertEqual(cumulative["path"], resolved["artifact"]["diffPath"])
        self.assertEqual(cumulative["sha256"], resolved["artifact"]["diffSha256"])
        self.assertEqual([path.name for path in native_path(Path(cumulative["path"]).parent).glob("*.patch")],
                         ["resolve-restore.patch"])
        self.assertIsNone(resolved["nextBoundaryRequestId"])
        self.assertFalse((checkout / "outside.txt").exists())
        self.assertEqual((checkout / "tracked.txt").read_text(encoding="utf-8"), "base\n")
        self.assertEqual((checkout / "src" / "feature.py").read_text(encoding="utf-8"), "value = 2\n")
        # The failed attempt, its failed turn and the original result receipt stay
        # exactly as they were: the delivery is recorded separately, not rewritten.
        self.assertEqual(self.ledger(board, run_id), before)
        with board.store.db.read() as connection:
            attempt = connection.execute(
                "SELECT * FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
            turn = connection.execute(
                "SELECT * FROM workflow_turns WHERE turn_id=?", (turn_id,)).fetchone()
            delivery = json.loads(connection.execute(
                "SELECT delivery_json FROM workflow_workspace_conflicts WHERE conflict_id=?",
                (conflict["conflictId"],),
            ).fetchone()["delivery_json"])
        self.assertEqual(attempt["shutdown_confirmed"], 1)
        self.assertEqual(turn["state"], "failed")
        self.assertIsNone(board.call("workflow_get", {"runId": run_id})["currentTurn"]["disposition"])
        payload = json.loads(attempt["result_json"])
        self.assertEqual(payload["status"], "failed")
        self.assertIn("workspaceSealError", payload["result"])
        self.assertIn("turn", payload["result"])
        self.assertEqual(set(delivery), {"resolvedFingerprint", "deliveredAt"})
        self.assertEqual(delivery["resolvedFingerprint"], resolved["resolvedFingerprint"])
        self.assertEqual(resolved["workspaceConflicts"][0]["delivery"], resolved["delivery"])
        # Acceptance needs no further model turn. The resolved artifact is verified
        # against a real target checkout that actually received it.
        target = self.verified_target(resolved["artifact"])
        accepted = board.call("workflow_accept", {
            "runId": run_id, "artifactId": resolved["artifactId"],
            "note": "reviewed the Host-resolved delivery",
            "target": {"path": str(target["path"]), "ref": "HEAD"},
            "beforeCommit": target["before"],
        })
        accepted_view = self.view(board, run_id)
        self.assertEqual(accepted["state"], "accepted")
        self.assertEqual(accepted_view["integrations"][0]["state"], "verified")
        self.assertEqual(accepted_view["integrations"][0]["sourceTree"], resolved["artifact"]["tree"])
        self.assertEqual(accepted_view["integrations"][0]["verification"]["matchingPaths"], ["src/feature.py"])
        self.assertEqual(accepted_view["workspaceConflicts"][0]["artifactId"], resolved["artifactId"])
        self.assertEqual(accepted_view["workspaceConflicts"][0]["delivery"], resolved["delivery"])
        self.assertEqual(self.ledger(board, run_id), before)

    def test_native_scope_only_failure_is_delivered_by_adoption(self):
        board, submitted, claimed, manifest, checkout = self.native_scope_failure(request_id="native-adopt")
        run_id = submitted["runId"]
        view = self.view(board, run_id)
        conflict = view["workspaceConflicts"][0]
        adopted = self.resolve(board, view, conflict, "adopt", note="the Host accepts this exact site")
        self.assertTrue(adopted["delivered"])
        self.assertEqual(adopted["state"], "delivered")
        self.assertEqual(adopted["action"], "adopt")
        self.assertEqual(adopted["artifact"]["action"], "adopt")
        record = self.resolution_record(board, adopted)
        self.assertEqual(record["version"], 4)
        self.assertEqual(record["actor"], {"role": "host"})
        self.assertEqual(record["note"], "the Host accepts this exact site")
        self.assertNotIn("reason", record)
        cumulative = adopted["artifact"]["cumulativePatch"]
        self.assertEqual(cumulative["baseCommit"], submitted["workspace"]["inputCommit"])
        self.assertIn("outside.txt", cumulative["changedPaths"])
        self.assertTrue(native_path(Path(cumulative["path"])).is_file())
        self.assertEqual(cumulative["path"], adopted["artifact"]["diffPath"])
        self.assertEqual(cumulative["sha256"], adopted["artifact"]["diffSha256"])
        self.assertEqual([path.name for path in native_path(Path(cumulative["path"]).parent).glob("*.patch")],
                         ["resolve-adopt.patch"])
        self.assertEqual((checkout / "outside.txt").read_text(encoding="utf-8"), "untracked outside\n")
        self.assertEqual((checkout / "tracked.txt").read_text(encoding="utf-8"), "outside the authorized scope\n")

    def test_partial_restore_and_abandon_never_deliver(self):
        board, submitted, claimed, manifest, checkout = self.native_scope_failure(request_id="native-partial")
        run_id = submitted["runId"]
        view = self.view(board, run_id)
        conflict = view["workspaceConflicts"][0]
        partial = self.resolve(board, view, conflict, "restore", paths=["outside.txt"],
                               note="only one path is safe to restore")
        self.assertFalse(partial["delivered"])
        self.assertEqual(partial["resolutionState"], "open")
        self.assertIsNone(partial["artifactId"])
        self.assertEqual(partial["state"], "awaiting-host")
        current = self.view(board, run_id)
        abandoned = self.resolve(board, current, current["workspaceConflicts"][0], "abandon",
                                 note="discard this failed round")
        self.assertFalse(abandoned["delivered"])
        self.assertEqual(abandoned["resolutionState"], "abandoned")
        record = self.resolution_record(board, abandoned)
        self.assertEqual(record["version"], 4)
        self.assertEqual(record["actor"], {"role": "host"})
        self.assertEqual(record["note"], "discard this failed round")
        self.assertNotIn("reason", record)
        self.assertEqual(abandoned["state"], "awaiting-host")
        self.assertIsNone(abandoned["delivery"])
        self.assertEqual((checkout / "src" / "feature.py").read_text(encoding="utf-8"), "value = 1\n")

    def test_a_scope_failure_without_a_native_turn_is_never_delivered(self):
        board, submitted, claimed, manifest, checkout = self.scoped_failure(request_id="no-native")
        view = self.view(board, submitted["runId"])
        conflict = view["workspaceConflicts"][0]
        resolved = self.resolve(board, view, conflict, "restore", paths=["outside.txt", "tracked.txt"],
                                note="restore a genuine harness failure")
        self.assertTrue(resolved["resolved"])
        self.assertFalse(resolved["delivered"])
        self.assertIsNone(resolved["delivery"])
        self.assertEqual(resolved["state"], "awaiting-host")
        with board.store.db.read() as connection:
            stored = connection.execute(
                "SELECT delivery_json FROM workflow_workspace_conflicts WHERE conflict_id=?",
                (conflict["conflictId"],),
            ).fetchone()["delivery_json"]
        self.assertIsNone(stored)

    def test_a_native_record_that_no_longer_validates_is_not_delivered(self):
        board, submitted, claimed, manifest, checkout = self.native_scope_failure(request_id="native-invalid")
        run_id = submitted["runId"]
        attempt_id = claimed["claim"]["attempt"]["attemptId"]
        with board.store.db.write() as connection:
            row = connection.execute(
                "SELECT result_json FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
            stored = json.loads(row["result_json"])
            stored["result"]["turn"]["provenance"]["rootSessionMatched"] = False
            connection.execute(
                "UPDATE attempts SET result_json=? WHERE attempt_id=?", (json.dumps(stored), attempt_id))
        view = self.view(board, run_id)
        conflict = view["workspaceConflicts"][0]
        resolved = self.resolve(board, view, conflict, "restore", paths=["outside.txt", "tracked.txt"],
                                note="the native record is broken")
        self.assertFalse(resolved["delivered"])
        self.assertEqual(resolved["state"], "awaiting-host")

    def test_native_attention_request_survives_as_the_next_boundary(self):
        board, submitted, claimed, manifest, checkout = self.native_scope_failure(
            request_id="native-attention", disposition="attention")
        run_id = submitted["runId"]
        view = self.view(board, run_id)
        conflict = view["workspaceConflicts"][0]
        resolved = self.resolve(board, view, conflict, "restore", paths=["outside.txt", "tracked.txt"],
                                note="settle the scope, keep the native question")
        self.assertTrue(resolved["resolved"])
        self.assertFalse(resolved["delivered"])
        self.assertEqual(resolved["state"], "awaiting-host")
        self.assertIsNotNone(resolved["nextBoundaryRequestId"])
        self.assertEqual(resolved["activeRequest"]["requestId"], resolved["nextBoundaryRequestId"])
        self.assertEqual(resolved["activeRequest"]["summary"], "Decide the scope.")
        self.assertEqual(resolved["activeRequest"]["attemptId"], claimed["claim"]["attempt"]["attemptId"])
        with board.store.db.read() as connection:
            delivery = connection.execute(
                "SELECT delivery_json FROM workflow_workspace_conflicts WHERE conflict_id=?",
                (conflict["conflictId"],),
            ).fetchone()["delivery_json"]
        self.assertIsNone(delivery)

    def test_scope_resolution_rebuilds_a_worker_request_from_a_sealed_v2_turn(self):
        board, submitted, claimed, _, _ = self.native_scope_failure(
            request_id="sealed-v2-attention", disposition="attention")
        run_id = submitted["runId"]
        attempt_id = claimed["claim"]["attempt"]["attemptId"]
        with board.store.db.write() as connection:
            report = json.loads(connection.execute(
                "SELECT result_json FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()[0])
            report["result"]["turn"].update(version=SEALED_V2_TURN_OUTPUT_VERSION, outcome={
                "disposition": "attention", "summary": "The draft is ready.",
                "remaining": [], "decisions": [], "artifacts": [],
                "request": {"summary": "Review the proposed scope.", "attempted": "Prepared a draft.",
                            "neededWork": "Decide which files to authorize.",
                            "expectedArtifacts": ["An approved file list."],
                            "acceptance": "Record the decision."},
            })
            retained = json.dumps(report)
            connection.execute("UPDATE attempts SET result_json=? WHERE attempt_id=?", (retained, attempt_id))
            connection.execute("UPDATE meta SET value='51' WHERE key='schema_version'")
            upgrade_to_schema_52(connection)
        view = self.view(board, run_id)
        resolved = self.resolve(board, view, view["workspaceConflicts"][0], "restore",
                                paths=["outside.txt", "tracked.txt"], note="Restore the affected files.")
        self.assertTrue(resolved["resolved"])
        self.assertFalse(resolved["delivered"])
        request = resolved["activeRequest"]
        self.assertEqual(request["requestId"], resolved["nextBoundaryRequestId"])
        self.assertEqual(request["attemptId"], attempt_id)
        for fact in ("Review the proposed scope.", "Prepared a draft.", "Decide which files to authorize.",
                     "An approved file list.", "Record the decision."):
            self.assertIn(fact, request["summary"])
        with board.store.db.read() as connection:
            self.assertEqual(connection.execute(
                "SELECT payload_json FROM workflow_requests WHERE request_id=?",
                (request["requestId"],)).fetchone()[0], "{}")
            self.assertEqual(connection.execute(
                "SELECT result_json FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()[0], retained)

    # -- scope v1 rows for every creation path --------------------------------
    def test_current_contract_runs_require_a_real_scope_v1_row(self):
        board = self.board()
        self.register(board)
        submitted = self.micro_task_submit(board, request_id="scope-row", scope=("src",))
        run_id = submitted["runId"]
        view = self.view(board, run_id)
        self.assertEqual(view["scope"]["scopeVersion"], 1)
        self.assertEqual(view["scope"]["writeScope"], ["src"])
        with board.store.db.read() as connection:
            rows = connection.execute(
                "SELECT scope_version FROM workflow_scope_versions WHERE run_id=? ORDER BY scope_version",
                (run_id,),
            ).fetchall()
        self.assertEqual([row["scope_version"] for row in rows], [1])
        # Absent state is an integrity error, never a legacy fallback that would
        # reauthorize a pre-slice run from its manifest.
        with board.store.db.write() as connection:
            connection.execute("DELETE FROM workflow_scope_versions WHERE run_id=?", (run_id,))
        with self.assertRaises(BoardError) as raised:
            self.view(board, run_id)
        self.assertEqual(raised.exception.code, "STATE_INTEGRITY")
        self.assertEqual(raised.exception.details["runId"], run_id)

if __name__ == "__main__":
    unittest.main()
