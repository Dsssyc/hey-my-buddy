"""The schema Worker uses one role policy and real native fixture deliveries."""
from __future__ import annotations

from pathlib import Path
import hashlib
import json
import threading
import tempfile
import uuid
from contextlib import nullcontext
import unittest
from types import SimpleNamespace
from unittest import mock

from hey_my_buddy.protocol.turn_checkpoint import input_hash
from hey_my_buddy.buddy.harnesses.claude import native_run
from hey_my_buddy.buddy.harnesses.registry import RUN_SEAMS, adapter, worker_format
from hey_my_buddy.protocol.capabilities import PERMISSION_LEVELS
from hey_my_buddy.protocol.harness_declarations import HARNESS_DECLARATIONS
from hey_my_buddy.buddy.harnesses.run_contract import RunIdentity
from hey_my_buddy.buddy.harnesses.run_contract import SessionService
from hey_my_buddy.buddy.roles import inline_run, run_controller, run_execution
from hey_my_buddy.json_codec import canonical_json
from hey_my_buddy.errors import BoardError
from buddy.harnesses.claude.test_native_run import BUDDY, NativeRunCase
from buddy.roles.test_role_prompts import real_turn_input, freeze_turn_input


class CodexSchemaTests(unittest.TestCase):
    def test_delivered_unanswered_inquiry_requires_host_attention(self):
        outcome = {"disposition": "completed", "summary": "Done", "remaining": [],
                   "decisions": [], "artifacts": [], "request": None}
        result = SimpleNamespace(value=SimpleNamespace(
            parsed=SimpleNamespace(value={"outcome": outcome})))
        for harness in ("codex", "claude"):
            policy = worker_format(harness)
            delivered, provenance = policy.delivery(
                result, {"unansweredDeliveredInquiries": 1})
            self.assertEqual(delivered["disposition"], "attention", harness)
            self.assertTrue(provenance["controllerAttention"])
            self.assertFalse(provenance[policy.validation_key])
            answered, _provenance = policy.delivery(
                result, {"unansweredDeliveredInquiries": 0})
            self.assertEqual(answered["disposition"], "completed", harness)
            attention = {**delivered, "request": {**delivered["request"], "summary": "My own request"}}
            attention_result = SimpleNamespace(value=SimpleNamespace(
                parsed=SimpleNamespace(value={"outcome": attention})))
            pending, _provenance = policy.delivery(
                attention_result, {"unansweredDeliveredInquiries": 1})
            self.assertEqual(pending["disposition"], "attention", harness)
            self.assertEqual(pending["request"], attention["request"])

    def test_schema_worker_gets_an_attempt_private_inquiry_service(self):
        from hey_my_buddy.buddy.harnesses.registry import run_seam
        for harness in ("codex", "claude"):
            with self.subTest(harness=harness), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                turn = real_turn_input()
                turn["executionWorkspace"]["access"] = "full"
                turn = freeze_turn_input(root, turn)
                (root / "input.json").write_text(canonical_json(turn), encoding="utf-8", newline="\n")
                (root / "task.txt").write_text("Task", encoding="utf-8", newline="\n")
                control = {"harness": harness, "privateRoot": str(root), "directory": str(root),
                           "stateDir": str(root),
                           "inputFile": str(root / "input.json"), "taskFile": str(root / "task.txt"),
                           "nativeRoot": str(root / "native"), "sessionRecordPath": str(root / "session.jsonl"),
                           "invocationId": "invocation",
                           "spec": {"provider": "fixture", "model": "fixture", "effort": "low"},
                           "cwd": str(root), "timeoutSeconds": 10,
                           "inquiry": {"resultsPath": str(root / "inquiry.results.jsonl")}}
                request, services, _observer, error, _parts = run_execution.worker_request(control, run_seam(harness))
                self.assertIsNone(error)
                self.assertEqual(services.inquiry.configuration["identity"]["turnId"], "turn")
                self.assertEqual(services.inquiry.configuration["inquiryJournalPath"], control["inquiry"]["resultsPath"])
                self.assertIn(services.inquiry.answer_tool, request.input_text)
                if harness == "codex":
                    self.assertEqual(services.inquiry.answer_tool, "hey_my_buddy_answer_inquiry")
                    self.assertFalse((root / "inquiry-bridge.json").exists())
                    self.assertNotIn("key", services.inquiry.configuration)
                self.assertEqual(request.session_services, ())

    def test_native_result_schema_offers_waiting_only_for_lead(self):
        for harness in ("codex", "claude"):
            with self.subTest(harness=harness):
                ordinary = worker_format(harness)
                lead = ordinary.for_turn({"context": {"delegationAuthority": True}})
                ordinary_choices = ordinary.schema["properties"]["outcome"]["anyOf"][0]["properties"]["disposition"]["enum"]
                lead_choices = lead.schema["properties"]["outcome"]["anyOf"][0]["properties"]["disposition"]["enum"]
                self.assertNotIn("waiting", ordinary_choices)
                self.assertIn("waiting", lead_choices)
                self.assertNotIn("waiting", ordinary.schema["properties"]["outcome"]["anyOf"][0]["properties"]["disposition"]["enum"])

    def test_worker_permission_capabilities_match_role_paths(self):
        expected = {
            "codex": ("codex", "inquiry", "workspace", "cancel", "artifacts", "deadline", "native-session",
                      "permission:none", "permission:web", "permission:read", "permission:write", "permission:full"),
            "claude": ("claude", "inquiry", "workspace", "cancel", "artifacts", "deadline", "permission:none", "permission:web", "permission:read", "permission:write", "permission:full"),
            "dsh": ("dsh", "inquiry", "workspace", "cancel", "artifacts", "deadline", "native-session",
                    "permission:none", "permission:web", "permission:read", "permission:write", "permission:full"),
            "zcode": ("zcode", "observe", "inquiry", "workspace", "cancel", "artifacts", "deadline", "native-session",
                      "permission:none", "permission:read", "permission:write", "permission:full"),
            "antigravity": ("antigravity", "inquiry", "workspace", "cancel", "artifacts", "deadline", "native-session",
                            "permission:none", "permission:read", "permission:write", "permission:full"),
        }
        for harness, capabilities in expected.items():
            with self.subTest(harness=harness):
                self.assertEqual(adapter(harness).capabilities, capabilities)

    def test_capabilities_are_derived_from_the_turn_declaration(self):
        from hey_my_buddy.protocol.capabilities import adapter_capabilities
        for harness in ("codex", "claude", "dsh", "zcode", "antigravity"):
            self.assertEqual(adapter(harness).capabilities, adapter_capabilities(harness))
            with self.subTest(harness=harness), mock.patch.dict(PERMISSION_LEVELS, {
                    harness: {"read": "enforced"}}):
                capabilities = adapter_capabilities(harness)
                self.assertEqual([value for value in capabilities if value.startswith("permission:")],
                                 ["permission:read"])

    def test_permission_levels_declare_enforcement(self):
        expected = {
            "codex": {"none": "convention", "web": "enforced", "read": "enforced", "write": "enforced", "full": "enforced"},
            "claude": {"none": "enforced", "web": "enforced", "read": "enforced", "write": "enforced", "full": "enforced"},
            "dsh": {"none": "enforced", "web": "enforced", "read": "enforced", "write": "enforced", "full": "enforced"},
            "zcode": {"none": "enforced", "read": "convention", "write": "convention", "full": "enforced"},
            # `write` is a convention: under `--sandbox` the `auto` mode lets a host-side
            # `write_file` reach other VCS repositories without asking, and no OS sandbox
            # means no `auto` mode at all (Antigravity CLI 1.5.22, macOS).
            "antigravity": {"none": "convention", "read": "enforced", "write": "convention", "full": "enforced"},
        }
        self.assertEqual(PERMISSION_LEVELS, expected)

    def test_every_worker_path_carries_the_frozen_workspace_access(self):
        for harness in ("codex", "claude", "dsh", "zcode", "antigravity"):
            for access in ("read", "write", "full"):
                with self.subTest(harness=harness, access=access), tempfile.TemporaryDirectory() as directory:
                    root = Path(directory)
                    turn = real_turn_input()
                    turn["executionWorkspace"]["access"] = access
                    turn = freeze_turn_input(root, turn)
                    (root / "input.json").write_text(canonical_json(turn), encoding="utf-8", newline="\n")
                    (root / "task.txt").write_text("Task", encoding="utf-8", newline="\n")
                    # The mount presents its tools with this harness's own MCP separator.
                    separator = HARNESS_DECLARATIONS[harness].mcp_tool_separator
                    finish = f"mcp{separator}test{separator}finish"
                    mount = SimpleNamespace(server_name="test", tool_contracts=[
                        {"name": "finish", "inputSchema": {"type": "object"}}])
                    binding = SimpleNamespace(services=SimpleNamespace(mount=mount),
                                              description=SessionService(tool_names=(finish,)),
                                              completion_tool=finish, checkpoint_tool="checkpoint",
                                              answer_tool="answer")
                    module = SimpleNamespace(prepare_services=lambda **_kwargs: binding, prepare_run_services=None)
                    control = {"harness": harness, "privateRoot": str(root), "directory": str(root),
                               "stateDir": str(root),
                               "inputFile": str(root / "input.json"), "taskFile": str(root / "task.txt"),
                               "nativeRoot": str(root / "native"), "sessionRecordPath": str(root / "session.jsonl"),
                               "invocationId": "invocation",
                               "spec": {"provider": "fixture", "model": "fixture", "effort": "low"},
                               "cwd": str(root), "timeoutSeconds": 10}
                    request, _services, _observer, error, _parts = run_execution.worker_request(control, module)
                    self.assertIsNone(error)
                    self.assertEqual(request.permission, access)

    def test_every_codex_object_has_required_properties_and_rejects_additions(self):
        def check(node):
            if isinstance(node, dict):
                if node.get("type") == "object":
                    self.assertEqual(set(node["required"]), set(node["properties"]))
                    self.assertIs(node["additionalProperties"], False)
                for child in node.values():
                    check(child)
            elif isinstance(node, list):
                for child in node:
                    check(child)

        check(worker_format("codex").schema)

    def test_native_schemas_expose_attention_with_a_closed_request(self):
        for harness in ("codex", "claude"):
            with self.subTest(harness=harness):
                completed, attention = worker_format(harness).schema["properties"]["outcome"]["anyOf"]
                self.assertEqual(completed["properties"]["disposition"]["enum"], ["completed"])
                self.assertEqual(attention["properties"]["disposition"]["enum"], ["attention"])
                request = attention["properties"]["request"]
                self.assertFalse(request["additionalProperties"])
                self.assertNotIn("suggestedBuddyId", request["properties"])
                self.assertEqual(set(request["required"]), set(request["properties"]))


class SchemaWorkerTests(NativeRunCase):
    def worker(self, case="ok", *, previous=None):
        self.fixture_case(case)
        root = self.base / uuid.uuid4().hex
        root.mkdir(mode=0o700)
        turn = real_turn_input()
        turn["previousSessionId"] = previous
        turn["executionWorkspace"]["access"] = "read"
        turn = freeze_turn_input(root, turn)
        (root / "input.json").write_text(canonical_json(turn), encoding="utf-8", newline="\n")
        (root / "task.txt").write_text("Do this bounded task", encoding="utf-8", newline="\n")
        control = {"operation": "worker", "harness": "claude", "spec": BUDDY,
                   "stateDir": str(root),
                   "invocationId": uuid.uuid4().hex, "privateRoot": str(root),
                   "directory": str(root), "nativeRoot": str(root / "native"),
                   "sessionRecordPath": str(root / "session.jsonl"),
                   "cwd": str(self.cwd), "timeoutSeconds": 10,
                   "inputFile": str(root / "input.json"), "taskFile": str(root / "task.txt"),
                   "outputFile": str(root / "output.json"),
                   "executionLiveFile": str(root / "execution-live.json"),
                   "live": {"instanceId": "a" * 64, "token": "b" * 64}}
        identity = RunIdentity(task_id="task", attempt_id="attempt", generation=1,
                               invocation_id=control["invocationId"], turn_id="turn",
                               input_sha256=input_hash(turn))
        handle = run_execution.InlineRunHandle(control, identity)
        with mock.patch.dict(RUN_SEAMS, {"claude": native_run}), \
                mock.patch.object(native_run, "prepare_run_services", return_value=None, create=True), \
                mock.patch.object(inline_run, "_inline_live", return_value=nullcontext(None)):
            result, request, verdict, code = inline_run.execute(
                control, handle)
        return root, turn, control, result, request, verdict, code

    def test_native_schema_delivery_keeps_the_shared_worker_record_and_original_read_scope(self):
        root, turn, control, result, request, verdict, code = self.worker()
        self.assertEqual(code, 0)
        self.assertNotIn("workerError", verdict)
        self.assertEqual(request.permission, "read")
        self.assertEqual(request.session_services, ())
        self.assertIn("Do this bounded task", request.input_text)
        record = json.loads((root / "output.json").read_bytes())
        self.assertEqual(record["outcome"]["disposition"], "completed")
        self.assertTrue(record["provenance"]["structuredOutputValidated"])
        self.assertEqual(record["attemptId"], request.identity.attempt_id)
        self.assertEqual(record["promptSha256"], hashlib.sha256(request.input_text.encode()).hexdigest())
        self.assertEqual(result.stop_evidence.native.group_state, "gone")

    def test_native_success_with_an_invalid_role_value_returns_a_failed_controller_exit(self):
        root, _turn, _control, result, _request, verdict, code = self.worker("bad-structured")
        self.assertEqual(result.end.status, "ok")
        self.assertEqual(code, 1)
        self.assertEqual(verdict["workerError"]["code"], "invalid-result")
        self.assertFalse((root / "output.json").exists())
        self.assertEqual(result.stop_evidence.native.group_state, "gone")

    def test_denied_permissions_turn_a_native_completed_value_into_role_attention(self):
        root, turn, control, result, request, _verdict, code = self.worker("permission")
        self.assertEqual(code, 0)
        payload = run_execution._worker_facts(result)
        self.assertFalse(run_execution._worker_reports(result, payload))
        record = json.loads((root / "output.json").read_bytes())
        self.assertEqual(record["outcome"]["disposition"], "attention")
        self.assertTrue(record["provenance"]["controllerAttention"])
        self.assertFalse(record["provenance"]["structuredOutputValidated"])
        self.assertGreater(payload["nativeAttention"]["requests"], 0)
        self.assertIn("WebFetch", record["outcome"]["summary"])

    def test_unreadable_role_evidence_keeps_the_native_result_and_stop(self):
        with mock.patch.object(run_execution, "worker_delivery", side_effect=OSError("missing evidence")):
            _root, _turn, _control, result, _request, verdict, code = self.worker()
        self.assertEqual(code, 1)
        self.assertEqual(verdict["workerError"]["code"], "invalid-role-result")
        self.assertEqual(result.end.status, "ok")
        self.assertEqual(result.stop_evidence.native.group_state, "gone")

    def test_an_initial_turn_with_a_previous_session_never_reaches_the_native_run(self):
        with mock.patch.object(native_run, "run", side_effect=AssertionError("native execution")):
            root, _turn, _control, result, _request, _verdict, code = self.worker(previous="old-session")
        self.assertEqual(code, 1)
        self.assertEqual(result.end.reason_code, "invalid-resume-mode")
        self.assertIs(result.model_responded, False)
        self.assertEqual(result.stop_evidence.native.group_state, "gone")
        self.assertFalse((root / "output.json").exists())

    def test_discovery_errors_need_explicit_boolean_native_stop_evidence(self):
        control = {"operation": "discover",
                   "arguments": {}, "harness": "claude", "cwd": str(self.cwd),
                   "privateRoot": str(self.base), "nativeRoot": str(self.base / "native"), "timeoutSeconds": 1}
        for stopped in (None, False, True, "true"):
            with self.subTest(stopped=stopped):
                error = RuntimeError("tokenSource none")
                error.discovery_shutdown_confirmed = stopped
                with mock.patch.dict(RUN_SEAMS, {"claude": native_run}), \
                        mock.patch.object(native_run, "run_discovery", side_effect=error):
                    frame, code = run_controller.execute(control, threading.Event())
                payload = json.loads(frame)
                self.assertEqual(code, 1)
                self.assertEqual(payload["error"], "tokenSource none")
                self.assertIs(payload["modelResponded"], False)
                self.assertIs(payload["processState"]["shutdownConfirmed"], stopped is True)

    def test_native_schemas_stay_fixed_and_codex_guidance_follows_projected_evidence(self):
        hashes = {
            "codex": "2d03b0c1f028543fa3f8b0f1084d092646b634c873bd26b80bbc505d50134825",
            "claude": "5ff083b80258fe5201563d95540837dddc1c7c1013085423c24606b866656ed3",
        }
        for name, schema_hash in hashes.items():
            with self.subTest(harness=name):
                format = worker_format(name)
                self.assertEqual(hashlib.sha256(canonical_json(format.schema).encode()).hexdigest(), schema_hash)
                turn = real_turn_input()
                self.assertNotIn("lastAssistantMessage", format.prompt("task", turn))
                turn["context"]["lastAssistantMessage"] = {"text": "earlier native evidence"}
                turn["resumeMode"] = "reconstructed-new-session"
                reconstructed = format.prompt("task", turn)
                self.assertIn("earlier native evidence", reconstructed.parts.context)
                self.assertEqual("lastAssistantMessage" in reconstructed.parts.delivery, name == "codex")
                turn["resumeMode"] = "native-session"
                self.assertNotIn("lastAssistantMessage", format.prompt("task", turn))
        self.assertEqual(PERMISSION_LEVELS["codex"]["read"], "enforced")
