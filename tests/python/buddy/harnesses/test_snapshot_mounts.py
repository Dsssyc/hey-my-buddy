"""Native snapshot contracts exercised through four offline CLI simulators."""
import json
import os
import tempfile
import unittest
from pathlib import Path

from buddy.harnesses.claude import test_native_run as claude
from buddy.harnesses.codex import test_native_run as codex
from buddy.harnesses.dsh import test_native_run as dsh
from buddy.harnesses.zcode import test_native_run as zcode
from buddy.harnesses.snapshot_support import assert_snapshot_run, mount_snapshot
from hey_my_buddy.buddy.harnesses.snapshot_mount import (
    ObservedSnapshotCalls, mounted_snapshot, prepare_snapshot_mount, selection_delivery, stdio_tool_names,
    verify_mounted_calls,
)
from hey_my_buddy.buddy.roles.run_observers import (
    MaintenanceCorrection, NoToolObserver, ReviewObserver,
)
from hey_my_buddy.paths import native_path
from hey_my_buddy.private_files import publish_snapshot


class SnapshotToolNamesTests(unittest.TestCase):
    def test_mounted_calls_require_the_configured_separator(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        reference, _ = publish_snapshot(root, "routing", "fixture", {
            "task": "Frozen task", "routingMode": "fast", "domainNodes": [], "buddies": [], "preferences": [],
        }, round=1)
        mount = prepare_snapshot_mount(
            invocation_root=root / "invocation", state_dir=root, identity={"attemptId": "attempt"},
            input_sha256="a" * 64,
            snapshot={"namespace": "routing", "owner": "fixture", "reference": reference, "round": 1})
        result = mounted_snapshot(mount).mcp_call("query_task", {})
        native = {"threadId": "thread", "turnId": "turn"}
        for separator, other in (("_", "__"), ("__", "_")):
            with self.subTest(separator=separator):
                tool = f"mcp{separator}hey_my_buddy_snapshot{separator}query_task"
                names = stdio_tool_names(mount, separator=separator)
                self.assertIn(tool, names)
                observed = ObservedSnapshotCalls(frozenset(names))
                observed.observe(native, "call", tool, arguments={}, result=result,
                                 started=True, completed=True, ok=True)
                verified = verify_mounted_calls(mount, observed, [native], separator=separator)
                self.assertEqual(len(verified.keys), 1)
                self.assertEqual(len(verified.coverage), 1)
                self.assertIsNone(verify_mounted_calls(mount, observed, [native], separator=other))

    def test_zero_coverage_and_failed_verification_have_different_deliveries(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        reference, _ = publish_snapshot(root, "routing", "fixture", {
            "task": "Frozen task", "routingMode": "fast", "domainNodes": [], "buddies": [], "preferences": [],
        }, round=1)
        mount = prepare_snapshot_mount(
            invocation_root=root / "invocation", state_dir=root, identity={"attemptId": "attempt"},
            input_sha256="a" * 64,
            snapshot={"namespace": "routing", "owner": "fixture", "reference": reference, "round": 1})
        name = "mcp__hey_my_buddy_snapshot__submit_decision"
        native = {"sessionId": "session", "turnId": "turn"}
        calls = ObservedSnapshotCalls(frozenset((name,)))
        verified = verify_mounted_calls(mount, calls, [native])
        value, completion = selection_delivery(verified, stream_complete=True)
        self.assertEqual(verified.coverage, [])
        self.assertTrue(completion.stream_end)
        self.assertEqual(value.schema_status, "unsubmitted")
        calls.observe(native, "unsigned", name, arguments={}, result="local refusal",
                      started=True, completed=True, ok=False)
        self.assertIsNone(verify_mounted_calls(mount, calls, [native]))
        value, completion = selection_delivery(None, stream_complete=False)
        self.assertIsNone(value)
        self.assertFalse(completion.stream_end)



class ClaudeSnapshotTests(claude.NativeRunCase):
    def test_snapshot_sessions_submit_in_one_turn_without_structured_output(self):
        schema = {"type": "object", "properties": {"choice": {"type": "string"}},
                  "required": ["choice"], "additionalProperties": False}
        for scope in ("none", "read"):
            with self.subTest(scope=scope):
                self.state_path.unlink(missing_ok=True)
                self.fixture_case("snapshot")
                request = self.request(scope=scope, schema=schema, timeout=45)
                request = mount_snapshot(request.model_copy(update={
                    "identity": request.identity.model_copy(update={"turn_id": None})}))
                correction = NoToolObserver()
                result = self.execute(request, observer=correction.observer)
                assert_snapshot_run(self, request, result)
                argv = self.fixture_state()["argv"]
                self.assertEqual(argv[argv.index("--allowedTools") + 1], "mcp__hey_my_buddy_snapshot__*")
                self.assertEqual("--strict-mcp-config" in argv, scope == "none")
                tools = argv[argv.index("--tools") + 1]
                self.assertEqual(tools == "", scope == "none")
                self.assertNotIn("ToolSearch", tools)
                self.assertNotIn("--json-schema", argv)
                self.assertEqual(self.fixture_state()["runs"], 1)
                self.assertEqual(result.usage.value["inputTokens"], 12)


class CodexSnapshotTests(codex.SeamCase):
    def test_snapshot_rpc_id_pairs_with_native_items_without_a_final_message(self):
        codex.select_fixture(os.environ, self.base, "codex", codex.FAST_FIXTURE)
        os.environ["HMB_CODEX_FIXTURE_STATE"] = str(self.base / "fast-trace.json")
        request = mount_snapshot(self.request(permission="none", output_schema=codex.FAST_SCHEMA, prompt="Pick a buddy"))
        self.set_case("snapshot")
        correction = NoToolObserver()
        result = codex.run(request, observer=correction.observer, services=None, cancelled=lambda: False)
        assert_snapshot_run(self, request, result)
        trace = json.loads(Path(os.environ["HMB_CODEX_FIXTURE_STATE"]).read_text(encoding="utf-8"))
        self.assertEqual(trace["thread"]["config"]["mcp_servers"], {"user-tool": {"enabled": False}})
        self.assertEqual(trace["thread"]["config"]["web_search"], "disabled")
        self.assertTrue(all(value is False for key, value in trace["thread"]["config"].items()
                            if key.startswith(("features.", "agents."))))
        self.assertEqual(len(trace["turns"]), 1)
        self.assertNotIn("outputSchema", trace["turns"][0])


    def test_code_mode_dynamic_calls_verify_in_none_and_read_without_raw_function_frames(self):
        from hey_my_buddy.protocol.tool_evidence import judge_tool_evidence, read_tool_calls
        codex.select_fixture(os.environ, self.base, "codex", codex.FAST_FIXTURE)
        for scope in ("none", "read"):
            with self.subTest(scope=scope):
                os.environ["HMB_CODEX_FIXTURE_STATE"] = str(self.base / f"{scope}-trace.json")
                request = mount_snapshot(self.request(permission=scope, output_schema=codex.FAST_SCHEMA, prompt="Pick a buddy"))
                self.set_case("snapshot-exec")
                observer = NoToolObserver().observer \
                    if scope == "none" else (lambda _facts: codex.FEEDBACK_CONTINUE)
                result = codex.run(request, observer=observer, services=None, cancelled=lambda: False)
                self.assertEqual(result.end.status, "ok", result.end.message)
                evidence = result.tool_evidence.value
                state = Path(request.private_state.state_dir)
                self.assertTrue(evidence["streamComplete"])
                self.assertEqual(evidence["toolCalls"], 3)
                self.assertIsNone(judge_tool_evidence(evidence, scope, state_dir=state))
                calls = list(read_tool_calls(evidence, state_dir=state))
                query_calls = [call for call in calls if call["facts"] == [{"toolName": "query_task", "category": "other"}]]
                self.assertEqual(len(query_calls), 2)
                self.assertTrue(all(call["sessionServiceVerified"] for call in query_calls))
                self.assertEqual({call["outcome"] for call in query_calls}, {"success", "failure"})
                self.assertEqual(evidence["toolSummary"], [
                    {"toolName": "exec", "calls": 1, "failed": 0, "unknown": 1},
                    {"toolName": "query_task", "calls": 2, "failed": 1, "unknown": 0},
                ])

    def test_code_mode_nested_command_stops_fast_snapshot_run_immediately(self):
        codex.select_fixture(os.environ, self.base, "codex", codex.FAST_FIXTURE)
        os.environ["HMB_CODEX_FIXTURE_STATE"] = str(self.base / "rogue-trace.json")
        request = mount_snapshot(self.request(permission="none", output_schema=codex.FAST_SCHEMA, prompt="Pick a buddy"))
        self.set_case("snapshot-exec-rogue")
        correction = NoToolObserver()
        result = codex.run(request, observer=correction.observer, services=None, cancelled=lambda: False)
        self.assertEqual(result.end.reason_code, "observer-interrupt", result.end.message)
        self.assertEqual(correction.stop_reason, "no-tool-violation")


class DshSnapshotTests(dsh.NativeRunCase):
    def test_snapshot_mount_submits_without_a_final_assistant_segment(self):
        for scope in ("none", "read"):
            with self.subTest(scope=scope):
                self.extra_agent_args = ["--prompt-mode", "final", "--no-answer-chunk", "--session-record", "usage"]
                request = mount_snapshot(self.fast_request("Pick a choice", scope=scope))
                correction = NoToolObserver()
                result = dsh.run(request, observer=correction.observer, services=None, cancelled=lambda: False)
                assert_snapshot_run(self, request, result)
                self.assertEqual(result.usage.value["nativeRecords"], 2)
                self.assertEqual(result.usage.value["inputTokens"], 3150)
                policy = result.effective_policy.tools.requested.value
                patch = native_path(Path(request.private_state.invocation_root) / "dsh-launch-patch.json")
                disabled = [row["id"] for row in json.loads(patch.read_text(encoding="utf-8")) if row.get("disabled")]
                self.assertEqual(disabled, policy["disabledRows"])
                self.assertEqual(disabled[-2:], ["mcp-resources", "plan-mode"])
                if scope == "read":
                    self.assertEqual(policy, {"permissionMode": "read-only", "disabledRows": ["mcp-resources", "plan-mode"]})


class ZcodeSnapshotTests(zcode.NativeRunCase):
    def snapshot_setup(self, scope, *, fault=""):
        os.environ["HMB_ZCODE_TEST_CASE"] = f"snapshot-{scope}{'-' + fault if fault else ''}"
        request = self.fast_request("Choose a buddy").model_copy(update={"permission": scope})
        observer = NoToolObserver() if scope == "none" else ReviewObserver()
        return mount_snapshot(request), observer

    def test_snapshot_submission_without_terminal_response_retains_usage(self):
        for scope in ("none", "read"):
            with self.subTest(scope=scope):
                request, observer = self.snapshot_setup(scope)
                result = zcode.run(request, observer=observer.observer, services=None, cancelled=lambda: False)
                assert_snapshot_run(self, request, result)
                self.assertTrue(result.tool_evidence.value["streamComplete"])
                self.assertEqual(result.usage.value["nativeRecords"], 1)
                self.assertIsNone(result.native_evidence)
                self.assertTrue(any(ref.kind == "unsupported-native-requests" for ref in result.evidence_refs))

    def test_snapshot_observers_stop_on_the_first_unexplained_frame(self):
        for scope, code in (("none", "no-tool-violation"), ("read", "router-tools-forbidden")):
            for fault, expected_calls in (("rogue", 0), ("child", 0), ("permission", 1), ("count", 2)):
                with self.subTest(scope=scope, fault=fault):
                    request, observer = self.snapshot_setup(scope, fault=fault)
                    stopped = []

                    def observe(facts):
                        feedback = observer.observer(facts)
                        if feedback.action == "stop":
                            stopped.append(facts)
                        return feedback

                    result = zcode.run(request, observer=observe, services=None, cancelled=lambda: False)
                    self.assertEqual(result.end.reason_code, "observer-interrupt", result.end.message)
                    self.assertEqual(observer.stop_reason, code)
                    self.assertFalse(stopped[0]["settled"])
                    self.assertEqual(stopped[0]["toolMarkerFrames"], 1)
                    self.assertEqual(stopped[0]["toolCalls"], expected_calls)
                    self.assertFalse(result.tool_evidence.value["streamComplete"])



class CorrectionPolicyTests(unittest.TestCase):


    def test_maintenance_keeps_legacy_observations_and_bounds_previous_answer(self):
        publications = []

        def publish(raw, index, observations):
            publications.append((raw, index, observations))
            return {
                "errors": [{"field": "$.summaries[0]"}],
                "missingReads": [],
                "staged": {"newNodes": [], "merges": [], "classifications": ["run-done"], "summaries": []},
            }

        raw = "x" * 5000
        for preserved in (True, False):
            observer = MaintenanceCorrection("Frozen maintenance request", publish,
                                             session_preserved=preserved)
            feedback = observer.observer({"settled": True, "rawAnswer": raw,
                                          "toolCalls": 1, "sessionToolCalls": 1})
            self.assertEqual(feedback.action, "correct")
            self.assertEqual(set(publications[-1][2]), {"toolCalls", "toolMarkerFrames", "deniedInteractions"})
            self.assertEqual("Frozen maintenance request" in feedback.input_text, not preserved)
            self.assertEqual("x" * 4000 in feedback.input_text, not preserved)
            self.assertNotIn(raw, feedback.input_text)

        structured = json.dumps({
            "newNodes": [], "merges": [],
            "classifications": [{"runId": "run-done", "domainNodeId": "d", "taskType": "change"}],
            "summaries": [{"kindId": "k1", "text": "s" * 4200, "citations": []}],
        })
        fresh = MaintenanceCorrection("Frozen maintenance request", publish, session_preserved=False)
        feedback = fresh.observer({"settled": True, "rawAnswer": structured,
                                   "toolCalls": 1, "sessionToolCalls": 1})
        self.assertEqual(feedback.action, "correct")
        self.assertNotIn("run-done", feedback.input_text.split("Unstaged draft", 1)[1])
        self.assertIn("s" * 4200, feedback.input_text)
