"""The registered role wiring for antigravity: the shared executors over the real run.

The harness record selected through the service's own file resolves the fake ``agy``; nothing
patches the launch seam. The micro task attempt runs in the real role controller over the real
launch chain (``launch_for`` → the selected record → the owned ACP client), the collection path
is the shared one, and a Host question reaches the running turn through the real live endpoint.
The tests register nothing themselves: without the registration they fail loudly at the seam
instead of silently keeping a second execution path.
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from blackboard.routing.fixtures.selection import fast_document
from buddy.harnesses.snapshot_support import decision
from hey_my_buddy.protocol.live import InquiryPayload, LiveReply, LiveRequest
from hey_my_buddy.protocol.turn_checkpoint import checkpoint_resumable, input_hash
from hey_my_buddy.buddy.roles import structured_call
from hey_my_buddy.paths import native_path
from hey_my_buddy.buddy.harnesses.base import Adapter, ExecutionContext, NoToolStructuredRequest
from hey_my_buddy.buddy.harnesses.registry import adapter, run_seam, worker_format
from hey_my_buddy.buddy.roles.controller import FastPreparation, start_router_preparation, worker_executor, worker_stop

from buddy.harnesses.antigravity.support import FAKE_AGY
from buddy.harnesses.fixture_selection import mock_role_workspace

CKROOT = Path(__file__).resolve().parents[5]

SPEC = {"adapter": "antigravity", "provider": "antigravity", "model": "gemini-4-pro", "effort": "high"}
SCHEMA = {"type": "object", "properties": {"choice": {"type": "string", "enum": ["a"]}},
          "required": ["choice"], "additionalProperties": False}


class AntigravityRoleCase(unittest.TestCase):
    """One private root; the micro task attempt runs through the shared executor."""

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(
            prefix="hey-my-buddy-antigravity-role-", dir=os.environ.get("HMB_CHECKS_TMPDIR", tempfile.gettempdir()))
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name).resolve()
        from hey_my_buddy.protocol.rpc_config import configure_client
        import c_two as cc
        configure_client(self.root / "state")
        self.addCleanup(cc.shutdown)
        self.cwd = self.root / "checkout"
        self.cwd.mkdir(mode=0o700)
        (self.cwd / "probe.txt").write_text("fixture file text\n", encoding="utf-8", newline="\n")
        mock_role_workspace(self)
        self.log = self.root / "logs" / "fake-agy.log"
        self.record = self.root / "harness-record.json"
        # The synthetic user store of a logged-in account, under this test's private home.
        self.store = self.root / "home" / ".gemini" / "antigravity-cli"
        native_path(self.store / "conversations").mkdir(mode=0o700, parents=True, exist_ok=True)
        native_path(self.store / "login.json").write_text("{}\n", encoding="utf-8", newline="\n")
        self.environment = {k: v for k, v in os.environ.items() if not k.startswith("HMB_")
                            and k not in ("VIRTUAL_ENV", "UV_PROJECT_ENVIRONMENT")}
        self.environment["PYTHONPATH"] = str(CKROOT / "src") + os.pathsep + \
            str(CKROOT / "tests" / "python") + os.pathsep + os.environ.get("PYTHONPATH", "")
        # A run inherits HOME by contract; the role-controller chain carries this test's
        # private one, so the agent's own tripwire holds off the invoking shell.
        self.environment.update(HOME=str(self.root / "home"), USERPROFILE=str(self.root / "home"),
                                HMB_STATE_DIR=str(self.root / "state"),
                                HMB_RUNTIME_ROOT=str(self.root / "runtime"),
                                HMB_DEV_SOURCE="1", HMB_HARNESS_RECORD_FILE=str(self.record))
        # The inline role inherits the test process's native home.
        self.enterContext(mock.patch.dict(os.environ, {
            "HOME": self.environment["HOME"], "USERPROFILE": self.environment["HOME"]}))

    def point_record(self, *extra: str) -> None:
        """Select the fake agy through the service's own record: the launch seam stays real."""
        command = [sys.executable, str(FAKE_AGY), "--log", str(self.log),
                   "--fixture-root", str(self.root), "--store", str(self.store), *extra]
        self.record.write_text(json.dumps({"antigravity": {"status": "ready", "command": command}}),
                               encoding="utf-8", newline="\n")

    def context(self, *, attempt="attempt-1", index=1, mode="initial", previous=None, access="write"):
        identity = {"version": 1, "taskId": "task", "attemptId": attempt, "generation": index,
                    "turnId": f"turn-{index}", "resumeMode": mode, "previousSessionId": previous,
                    "context": {}, "executionWorkspace": {"path": str(self.cwd), "access": access}}
        return ExecutionContext(
            task_id="task", attempt_id=attempt, generation=index,
            session_record_path=str(self.root / f"session-{attempt}.jsonl"),
            spec={**SPEC, "cwd": str(self.cwd), "task": "fixture micro task task",
                  "expectedSeconds": 1, "modelResponseWaitSeconds": 20},
            directory=self.root / "attempts" / attempt, runtime={}, environment=dict(self.environment),
            turn={"turnId": f"turn-{index}", "input": identity})

    def execute(self, context, *extra: str, scenario="completed"):
        self.point_record("--prompt-mode", "micro-task", "--scenario", scenario, "--steer-wait", "12", *extra)
        executor = worker_executor("antigravity")
        executor.prepare(context)
        handle = executor.start(context)
        self.addCleanup(lambda: (handle.terminate(grace_seconds=0.2), handle.wait(15)) if not handle.finished else None)
        self.assertIsNotNone(handle.wait(40), "the role controller did not settle")
        return handle, executor.collect(handle, context)

    def agent_log(self) -> list[dict]:
        return [json.loads(line) for line in native_path(self.log).read_text(encoding="utf-8").splitlines() if line.strip()]

    def wait_for(self, predicate, timeout: float = 30.0):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            value = predicate() if self.log.exists() else None
            if value:
                return value
            time.sleep(0.02)
        return None


class DescriptionSeamTests(AntigravityRoleCase):
    def test_the_description_has_no_legacy_execution_entries(self):
        description = adapter("antigravity")
        self.assertIs(description.native_resume, True)
        self.assertIs(description.interrupted_resume, True)
        self.assertIn("native-session", description.capabilities)
        self.assertNotIsInstance(description, Adapter)
        for entry in ("prepare", "start", "collect", "cancel", "start_no_tool_structured",
                      "start_read_only_structured", "arguments", "inquiry_paths",
                      "inquiry_credentials"):
            self.assertFalse(hasattr(description, entry), entry)
        self.assertIsNone(importlib.util.find_spec("hey_my_buddy.buddy.harnesses.antigravity.runner"))
        self.assertIs(description.validate_turn_provenance, run_seam("antigravity").validate_turn_provenance)
        module = run_seam("antigravity")
        for operation in ("run", "run_discovery", "run_delete_sessions", "check_preparation", "prepare_services",
                          "validate_turn_provenance", "validate_checkpoint", "session_facts", "native_evidence",
                          "make_inquiry_bridge"):
            self.assertTrue(callable(getattr(module, operation)), operation)
        self.assertIsNone(module.prepare_run_services)
        self.assertEqual(module.supported_request_controls, ("resume_checkpoint",))
        self.assertIs(worker_executor("antigravity").module, module)
        self.assertIsNone(worker_format("antigravity"),
                          "the micro task role rules come from the shared worker services, not a format")

    def test_check_preparation_and_availability_follow_the_selected_record(self):
        from hey_my_buddy import harness_selection
        from hey_my_buddy.buddy.harnesses import discovery
        seam = run_seam("antigravity")
        description = adapter("antigravity")
        ready = {"status": "ready", "command": ["/installed/agy"]}
        with mock.patch.object(harness_selection, "selected", return_value=ready):
            self.assertIsNone(seam.check_preparation({}, {"HMB_STATE_DIR": os.environ["HMB_STATE_DIR"]}))
            self.assertEqual(description.available(), (True, None))
        bad = {"status": "login-required", "reason": {"code": "harness.login-required", "params": {"operation": "probe"}}}
        with mock.patch.object(harness_selection, "selected", return_value=bad):
            self.assertEqual(description.available(), (False, "harness.login-required"))
            with self.assertRaises(Exception) as caught:
                seam.check_preparation({}, {"HMB_STATE_DIR": os.environ["HMB_STATE_DIR"]})
            self.assertEqual(caught.exception.code, "HARNESS_UNAVAILABLE")
        detected = {"status": "ready", "available": True, "command": ["/installed/agy"]}
        with mock.patch.object(harness_selection, "selected", return_value=None), \
                mock.patch.object(discovery, "discover", return_value=detected) as scan:
            self.assertEqual(description.available(), (True, None))
            self.assertIsNone(seam.check_preparation({}, {"HMB_STATE_DIR": os.environ["HMB_STATE_DIR"]}))
            # Availability and preparation each fall back to the same bounded scan.
            self.assertEqual(scan.call_count, 2)
            scan.assert_called_with("antigravity", state_dir=mock.ANY, environment=mock.ANY)
        failed = {"status": "missing", "available": False,
                  "reason": {"code": "harness.not-found", "params": {"operation": "probe"}}}
        with mock.patch.object(harness_selection, "selected", return_value=None), \
                mock.patch.object(discovery, "discover", return_value=failed):
            self.assertEqual(description.available(), (False, "harness.not-found"))
            with self.assertRaises(Exception) as caught:
                seam.check_preparation({}, {"HMB_STATE_DIR": os.environ["HMB_STATE_DIR"]})
            self.assertEqual(caught.exception.code, "HARNESS_UNAVAILABLE")


class WorkerRegisteredRunTests(AntigravityRoleCase):
    def test_the_worker_delivers_through_the_selected_record_and_keeps_its_session_inventoried(self):
        self.server = "hey_my_buddy_" + hashlib.sha256(b"attempt-1").hexdigest()[:16]
        context = self.context()
        handle, outcome = self.execute(context)
        self.assertEqual(outcome.status, "ok", outcome.to_report())
        request = handle.request
        result = handle.result
        self.assertEqual(request.identity, result.identity)
        self.assertEqual(request.permission, "write")
        self.assertEqual(request.identity.input_sha256, input_hash(context.turn_input))
        turn = outcome.result["turn"]
        self.assertEqual(turn["outcome"], result.value.parsed.value)
        self.assertEqual(turn["outcome"]["disposition"], "completed")
        provenance = turn["provenance"]
        self.assertEqual((provenance["harness"], provenance["nativeSessionId"], provenance["receiptVerified"],
                          provenance["steeredPrompts"]),
                         ("antigravity", turn["sessionId"], True, 0))
        self.assertEqual([row["tool"] for row in self.agent_log() if row.get("event") == "mcp-result"],
                         [f"mcp_{self.server}_hey_my_buddy_finish_turn"])
        self.assertEqual(self.server, "hey_my_buddy_" + hashlib.sha256(b"attempt-1").hexdigest()[:16])
        # The launch flags the write level asks for reached the real launch chain.
        self.assertEqual(next(row for row in self.agent_log() if row.get("event") == "launch-face")["flags"],
                         ["--sandbox"])
        native = outcome.result["nativeSession"]
        self.assertEqual((native["harness"], native["sessionId"], native["storageOwner"], native["resumeMode"]),
                         ("antigravity", turn["sessionId"], "harness-user-store", "initial"))
        self.assertTrue(native["bindingPresent"])
        self.assertTrue(native["resumable"], "the native facts carry a verified complete turn")
        # The checkpoint the deletion inventory binds a user-store session by: an ACP turn
        # names no native turn id, and none is claimed.
        checkpoint = outcome.result["nativeCheckpoint"]
        self.assertEqual((checkpoint["sessionId"], checkpoint["taskId"], checkpoint["attemptId"],
                          checkpoint["nativeTurnStatus"], checkpoint["bindingSaved"]),
                         (turn["sessionId"], "task", "attempt-1", "completed", True))
        self.assertNotIn("nativeTurnId", outcome.result)
        self.assertEqual(outcome.result["inquiry"]["deliveryMode"], "realtime")
        self.assertIn("nativeAttention", outcome.result)
        self.assertIs(outcome.result["attentionRequired"], False,
                      "no native interactive request was refused in this turn")
        # The write level is a convention for this harness, and the receipt says so.
        self.assertEqual(outcome.result["nativeEvidence"],
                         {"permission": {"level": "write", "enforcement": "convention"}})
        self.assertEqual(outcome.result["tokenUsage"]["completeness"], "complete")
        self.assertEqual(handle.pid, os.getpid())
        self.assertEqual(result.stop_evidence.native.group_state, "gone")

    def test_pre_prompt_failure_collects_the_session_for_deletion_without_resume(self):
        _handle, outcome = self.execute(self.context(), "--fact-case", "mode-readback-unread")
        self.assertEqual(outcome.result["code"], "configuration-mismatch")
        native = outcome.result["nativeSession"]
        checkpoint = outcome.result["nativeCheckpoint"]
        self.assertTrue(native["captured"])
        self.assertEqual(native["resumeMode"], "initial")
        self.assertFalse(native["resumable"])
        self.assertEqual(checkpoint["sessionId"], native["sessionId"])
        self.assertIs(checkpoint["nativeTurnStarted"], False)
        self.assertIs(checkpoint["bindingSaved"], True)
        self.assertFalse(checkpoint_resumable(outcome.result, {**checkpoint, "nativeTurnStatus": "interrupted"}))

    def test_an_answered_host_question_flows_through_the_live_endpoint_into_the_turn(self):
        context = self.context()
        holder: list = []
        self.point_record("--prompt-mode", "micro-task", "--scenario", "steer", "--steer-wait", "20")
        executor = worker_executor("antigravity")
        executor.prepare(context)

        def attempt():
            handle = executor.start(context)
            holder.append(handle)
            self.addCleanup(lambda: handle.terminate(grace_seconds=0.2) if not handle.finished else None)

        thread = threading.Thread(target=attempt)
        thread.start()
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline and not (holder and holder[0].request):
            time.sleep(0.05)
        self.assertTrue(holder and holder[0].request, "the inline run never published its request")
        request = holder[0].request
        channel = None
        while time.monotonic() < deadline:
            endpoint = holder[0].live_endpoint if holder else None
            if endpoint is not None:
                channel = endpoint
                break
            time.sleep(0.05)
        self.assertIsNotNone(channel, "the held controller endpoint never became ready")
        self.assertEqual(channel.identity, request.identity)
        self.assertIsNotNone(self.wait_for(lambda: [row for row in self.agent_log() if row.get("event") == "command-running"]),
                             "the steered turn never began its command")
        live_request = LiveRequest(identity=request.identity, request_id="live-1", kind="inquiry",
                                   payload=InquiryPayload(question_id="inq-1",
                                                          question="bounded wiring question"))
        reply = None
        while time.monotonic() < deadline:
            reply = LiveReply.model_validate_json(channel.request_local(
                live_request, timeout_ms=1000, deadline_monotonic=time.monotonic() + 1))
            if reply.status != "unavailable":
                break
            time.sleep(0.05)
        self.assertEqual(reply.status, "queued", (reply.status, reply.reason_code, reply.error_code))
        thread.join(timeout=60)
        handle = holder[0]
        self.assertIsNotNone(handle.wait(30))
        outcome = executor.collect(handle, context)
        self.assertEqual(outcome.status, "ok", outcome.to_report())
        self.assertEqual(outcome.result["turn"]["outcome"]["disposition"], "completed",
                         "the answered question no longer blocks the completed finish")
        result = handle.result
        self.assertEqual(outcome.result["turn"]["provenance"]["steeredPrompts"], 1)
        # Both prompts' usage is the attempt's.
        self.assertEqual(outcome.result["tokenUsage"]["nativeRecords"], 2)
        self.assertEqual(outcome.result["tokenUsage"]["inputTokens"], (900 + 500) + (700 + 300))
        report = json.loads(native_path(Path(next(
            ref for ref in result.evidence_refs if ref.kind == "inquiry-report").location)).read_text(encoding="utf-8"))
        self.assertEqual((report["deliveryMode"], report["answered"]), ("realtime", 1))
        journal = Path(handle.role_run_control["inquiry"]["resultsPath"])
        states = [json.loads(line).get("state") for line in native_path(journal).read_text(encoding="utf-8").splitlines()
                  if line.strip() and json.loads(line).get("inquiryId")]
        self.assertEqual(states, ["queued", "delivered", "answered"])
        self.assertEqual(sum(row.get("event") == "mcp-result" and row["tool"].endswith("_hey_my_buddy_answer_inquiry")
                             for row in self.agent_log()), 1)

    def test_a_pause_cancels_the_prompt_and_keeps_the_session_resumable(self):
        from hey_my_buddy.buddy.runtime.execution import classify_termination

        context = self.context()
        self.point_record("--prompt-mode", "micro-task", "--scenario", "cancel")
        executor = worker_executor("antigravity")
        executor.prepare(context)
        handle = executor.start(context)
        self.addCleanup(lambda: (handle.terminate(grace_seconds=0.2), handle.wait(15)) if not handle.finished else None)
        self.assertIsNotNone(self.wait_for(lambda: [row for row in self.agent_log() if row.get("event") == "hanging-prompt"]),
                             "the fixture prompt did not start")
        worker_stop(executor, handle, stop_initiator="pause", grace_deadline=time.monotonic() + 10)
        self.assertIsNotNone(handle.wait(30), "the paused turn did not settle")
        outcome = executor.collect(handle, context)
        self.assertEqual(outcome.status, "cancelled", outcome.to_report())
        self.assertTrue(outcome.shutdown_confirmed)
        self.assertEqual(classify_termination(outcome, timed_out=False, cancel_requested=True,
                                              stop_initiator="pause"), "pause")
        self.assertIs(outcome.result["wrapUpDelivered"], False)
        self.assertNotIn("turn", outcome.result)
        self.assertTrue(handle.result.stop_evidence.interrupt.requested)
        native = outcome.result["nativeSession"]
        self.assertTrue(native["resumable"], outcome.to_report())
        self.assertEqual(native["storageOwner"], "harness-user-store")
        checkpoint = outcome.result["nativeCheckpoint"]
        self.assertEqual((checkpoint["sessionId"], checkpoint["nativeTurnStatus"]), (native["sessionId"], "interrupted"))
        self.assertEqual(sum(row.get("event") == "cancel-received" for row in self.agent_log()), 1)

    def test_a_later_attempt_resumes_the_paused_session_through_the_shared_executor(self):
        first = self.context()
        self.point_record("--prompt-mode", "micro-task", "--scenario", "cancel")
        executor = worker_executor("antigravity")
        executor.prepare(first)
        handle = executor.start(first)
        self.addCleanup(lambda: (handle.terminate(grace_seconds=0.2), handle.wait(15)) if not handle.finished else None)
        self.assertIsNotNone(self.wait_for(lambda: [row for row in self.agent_log() if row.get("event") == "hanging-prompt"]),
                             "the fixture prompt did not start")
        worker_stop(executor, handle, stop_initiator="pause", grace_deadline=time.monotonic() + 10)
        self.assertIsNotNone(handle.wait(30))
        paused = executor.collect(handle, first)
        session_id = paused.result["nativeSession"]["sessionId"]

        second = self.context(attempt="attempt-2", index=2, mode="native-session", previous=session_id)
        handle, outcome = self.execute(second)
        self.assertEqual(outcome.status, "ok", outcome.to_report())
        self.assertEqual(outcome.result["turn"]["sessionId"], session_id)
        self.assertEqual((outcome.result["turn"]["resumeMode"], outcome.result["turn"]["previousSessionId"]),
                         ("native-session", session_id))
        self.assertIsNone(run_seam("antigravity").validate_turn_provenance(outcome.result["turn"]))
        native = outcome.result["nativeSession"]
        self.assertEqual((native["sessionId"], native["resumeMode"]), (session_id, "native-session"))
        self.assertTrue(native["resumable"])
        methods = [row["raw"]["method"] for row in self.agent_log()
                   if row.get("dir") == "in" and (row.get("raw") or {}).get("method") and "id" in row["raw"]]
        self.assertEqual(methods.count("session/resume"), 1)
        self.assertEqual(methods.count("session/new"), 1, "only the first attempt opened a session")

    def test_native_resume_without_a_binding_reports_no_model_start(self):
        context = self.context(index=2, mode="native-session", previous="never-bound-session")
        _handle, outcome = self.execute(context)
        self.assertEqual(outcome.status, "failed", outcome.to_report())
        self.assertEqual(outcome.result["code"], "native-resume-unavailable")
        self.assertIs(outcome.result["modelResponded"], False)
        self.assertTrue(outcome.shutdown_confirmed)
        self.assertNotIn("turn", outcome.result)
        self.assertNotIn("nativeCheckpoint", outcome.result)

    def test_a_changed_provenance_reference_fails_without_losing_the_real_stop(self):
        context = self.context()
        handle, original = self.execute(context)
        self.assertEqual(original.status, "ok", original.to_report())
        result = handle.result
        reference = next(ref for ref in result.evidence_refs if ref.kind == "turn-provenance")
        value = json.loads(native_path(Path(reference.location)).read_text(encoding="utf-8"))
        value["receiptVerified"] = False
        native_path(Path(reference.location)).write_text(json.dumps(value), encoding="utf-8", newline="\n")
        refused = worker_executor("antigravity").collect(handle, context)
        self.assertEqual(refused.status, "failed")
        self.assertTrue(refused.shutdown_confirmed)
        self.assertEqual(refused.result["code"], "invalid-role-result")
        self.assertNotIn("turn", refused.result)
        self.assertNotIn("workspaceSeal", refused.result)

    def test_a_changed_checkpoint_file_fails_the_collection(self):
        context = self.context()
        handle, original = self.execute(context)
        self.assertEqual(original.status, "ok", original.to_report())
        result = handle.result
        reference = next(ref for ref in result.evidence_refs if ref.kind == "native-checkpoint")
        native_path(Path(reference.location)).write_text("{}", encoding="utf-8", newline="\n")
        refused = worker_executor("antigravity").collect(handle, context)
        self.assertEqual(refused.status, "failed")
        self.assertEqual(refused.result["code"], "invalid-role-result")
        self.assertNotIn("turn", refused.result)


class FastAndNativeOperationTests(AntigravityRoleCase):
    def invoke(self, *, timeout=20, submit=False):
        context = ExecutionContext("task", "attempt-1", 1, {**SPEC, "cwd": str(self.cwd),
                                  "modelResponseWaitSeconds": timeout}, self.root / "attempt-1", {},
            self.environment, session_record_path=str(self.root / "session-attempt-1.jsonl"))
        if submit:
            buddy = {key: SPEC[key] for key in ("provider", "model", "effort")}
            context.decision_input = fast_document(
                Path(self.environment["HMB_STATE_DIR"]), "fixture", {"harness": "antigravity", **buddy}, [])
        request = NoToolStructuredRequest(str(self.cwd), "Choose a buddy", None if submit else SCHEMA)
        handle = start_router_preparation(FastPreparation("antigravity", request, context, self.cwd))
        self.addCleanup(lambda: (handle.terminate(grace_seconds=0.1), handle.wait(15)) if not handle.finished else None)
        self.assertIsNotNone(handle.wait(timeout + 10))
        return context, handle, structured_call.collect(handle)

    def test_a_settled_fast_call_reports_the_public_receipt_over_the_selected_record(self):
        self.point_record("--prompt-mode", "final", "--final-answer", '{"choice":"a"}')
        context, handle, outcome = self.invoke()
        self.assertEqual(outcome.status, "ok", outcome.to_report())
        self.assertTrue(outcome.shutdown_confirmed)
        self.assertEqual(outcome.result["usage"]["toolCalls"], 0)
        self.assertEqual(outcome.result["correctionCount"], 0)
        self.assertEqual(outcome.result["rawAnswer"], '{"choice":"a"}')
        self.assertEqual(outcome.result["tokenUsage"]["source"], "antigravity/acp-session-prompt")
        request = handle.request
        self.assertEqual(request.identity, handle.result.identity)
        self.assertEqual(request.permission, "none")
        self.assertEqual(request.session_services, ())
        self.assertEqual(handle.pid, os.getpid())
        launch = next(row for row in self.agent_log() if row.get("event") == "launch-face")
        self.assertEqual(launch["flags"], [])
        self.assertEqual([row["value"] for row in self.agent_log() if row.get("event") == "config-set"],
                         ["gemini-4-pro", "high", "default"])

    def test_rejected_submission_is_corrected_in_one_native_prompt(self):
        self.point_record("--prompt-mode", "final", "--final-answer", "")
        _context, handle, outcome = self.invoke(submit=True)
        self.assertEqual(outcome.status, "ok", outcome.to_report())
        self.assertEqual(outcome.result["correctionCount"], 1)
        self.assertTrue(handle.result.completion_evidence.stream_end)
        self.assertEqual(outcome.result["decision"], decision())
        self.assertEqual(outcome.result["decisionCallId"], "submitted")
        methods = [row["raw"]["method"] for row in self.agent_log()
                   if row.get("dir") == "in" and (row.get("raw") or {}).get("method") and "id" in row["raw"]]
        self.assertEqual((methods.count("session/new"), methods.count("session/prompt")), (1, 1))

    def test_discovery_and_deletion_route_through_the_seam_over_the_selected_record(self):
        from hey_my_buddy.harness_selection import bound
        self.point_record()
        record = {"harness": "antigravity", **json.loads(self.record.read_text(encoding="utf-8"))["antigravity"]}
        with mock.patch.dict(os.environ, {"HMB_STATE_DIR": self.environment["HMB_STATE_DIR"]}):
            with bound([record], environment={**self.environment}):
                catalog = adapter("antigravity").discover_models(state_dir=Path(self.environment["HMB_STATE_DIR"]))
                (self.store / "conversations" / "conv-x.json").write_text("{}\n", encoding="utf-8", newline="\n")
                deleted = adapter("antigravity").delete_sessions(["conv-x"], state_dir=Path(self.environment["HMB_STATE_DIR"]))
        self.assertEqual((catalog["harness"], catalog["source"]), ("antigravity", "antigravity-acp-session-new"))
        self.assertEqual(catalog["discoveries"], [{"harness": "antigravity", "status": "complete",
                                                   "accountStatus": "confirmed"}])
        self.assertEqual({model["id"]: model["efforts"] for model in catalog["providers"][0]["models"]}[ "gemini-pro-orchestrator"],
                         ["default"])
        methods = [row["raw"]["method"] for row in self.agent_log()
                   if row.get("dir") == "in" and (row.get("raw") or {}).get("method") and "id" in row["raw"]]
        self.assertNotIn("session/prompt", methods, "discovery never sends a prompt")
        self.assertEqual(deleted, {"conv-x": "deleted"})
        cleans = [row["argv"] for row in self.agent_log() if row.get("event") == "conversations-clean"]
        self.assertEqual(len(cleans), 2)
        self.assertEqual(cleans[-1], ["--yes", "--", "conv-x"])
        self.assertEqual(sorted(path.name for path in (self.store / "conversations").iterdir()), [])


if __name__ == "__main__":
    unittest.main()
