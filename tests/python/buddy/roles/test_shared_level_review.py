"""DSH and ZCode Router review through the shared role and native run seams.

Both native processes are private offline fixtures. The Router receives a
decision through its mounted submission tool and verifies its frozen
input only after the native process has stopped.
"""
from __future__ import annotations

import os
import json
from contextlib import nullcontext
from pathlib import Path
from unittest import mock
import uuid

from buddy.harnesses.dsh.test_native_run import NativeRunCase as DshNativeCase
from buddy.harnesses.zcode.test_native_run import NativeRunCase as ZcodeNativeCase
from blackboard.routing.test_router_prompt import candidate as router_candidate
from hey_my_buddy.blackboard.routing import router
from hey_my_buddy.buddy.harnesses.base import ExecutionContext
from hey_my_buddy.buddy.harnesses.run_contract import RunIdentity
from hey_my_buddy.buddy.roles import inline_run, run_execution
from hey_my_buddy.buddy.roles.router import DecisionAdapter
from hey_my_buddy.protocol.tool_evidence import judge_tool_evidence
from buddy.harnesses.snapshot_support import decision
from hey_my_buddy.protocol import router_selection
from hey_my_buddy.private_files import publish_snapshot


class _ReviewCases:
    harness: str

    def prepare_fixture(self):
        raise NotImplementedError

    def native_prompts(self):
        raise NotImplementedError

    def review_context(self, document: dict) -> ExecutionContext:
        cwd = self.base / "cwd" if self.harness == "dsh" else self.cwd
        return ExecutionContext(
            task_id="task", attempt_id="attempt", generation=1,
            spec={"provider": self.provider, "model": self.model,
                  "effort": self.effort, "cwd": str(cwd), "modelResponseWaitSeconds": 10},
            directory=self.base / ("router-attempt-" + uuid.uuid4().hex),
            runtime={}, environment=dict(os.environ),
            decision_input=document,
            session_record_path=str(self.base / ("session-" + uuid.uuid4().hex + ".jsonl")))

    def document(self) -> dict:
        base = {"domainNodes": [], "routingMode": "review", "task": "Choose the legal buddy",
                "preferences": [], "buddies": [router_candidate()], "protocolVersion": router_selection.VERSION}
        owner = uuid.uuid4().hex
        state = Path(os.environ["HMB_STATE_DIR"])
        reference, _ = publish_snapshot(state, "routing", owner, base, round=1)
        return {"routingMode": "review", "task": base["task"], "buddy": {"harness": self.harness},
                "snapshot": {"namespace": "routing", "owner": owner, "reference": reference, "round": 1},
                "inputSha256": reference["sha256"]}

    def test_inline_review_returns_a_structured_answer_under_read(self):
        self.prepare_fixture()
        root = self.base / ("inline-review-" + uuid.uuid4().hex)
        root.mkdir(mode=0o700)
        cwd = self.base / "cwd" if self.harness == "dsh" else self.cwd
        document = self.document()
        control = {
            "operation": "review", "harness": self.harness,
            "spec": {"provider": self.provider, "model": self.model, "effort": self.effort},
            "taskId": "task", "attemptId": "attempt", "generation": 1,
            "invocationId": uuid.uuid4().hex, "privateRoot": str(root),
            "stateDir": os.environ["HMB_STATE_DIR"],
            "directory": str(root), "nativeRoot": str(root / "native"),
            "sessionRecordPath": str(root / "session.jsonl"), "cwd": str(cwd),
            "snapshot": document["snapshot"],
            "inputSha256": document["inputSha256"],
            "readOnlyRequest": {"prompt": "Choose the legal buddy",
                                "outputSchema": None,
                                "captureEvidence": False},
        }
        identity = RunIdentity(task_id="task", attempt_id="attempt", generation=1,
                               invocation_id=control["invocationId"])
        handle = run_execution.InlineRunHandle(control, identity)
        with mock.patch.object(inline_run, "_inline_live", return_value=nullcontext(None)):
            result, request, verdict, code = inline_run.execute(control, handle)
        payload = run_execution._review_result(result, request, verdict)
        self.assertEqual(code, 0, result.end)
        self.assertEqual(request.permission, "read")
        self.assertEqual(request.input_text, "Choose the legal buddy")
        self.assertIsNone(request.output_schema)
        self.assertEqual(self.native_prompts(), [request.input_text])
        self.assertEqual(payload["decision"], decision())
        self.assertEqual(payload["usage"]["toolCalls"], 4)
        self.assertIsNone(judge_tool_evidence(payload["toolEvidence"], "read",
                                               state_dir=Path(control["stateDir"])))
        self.assertEqual(result.effective_policy.tools.requested.value["mode" if self.harness == "zcode" else "permissionMode"],
                         "yolo" if self.harness == "zcode" else "read-only")
        self.assertEqual(result.stop_evidence.native.group_state, "gone")

    def test_router_accepts_an_unchanged_frozen_copy(self):
        self.prepare_fixture()
        document = self.document()
        context = self.review_context(document)
        adapter = DecisionAdapter()
        with mock.patch.object(inline_run, "_inline_live", return_value=nullcontext(None)):
            adapter.prepare(context)
            handle = adapter.start(context)
            self.addCleanup(lambda: handle.terminate(grace_seconds=0.1) if not handle.finished else None)
            self.assertEqual(handle.wait(20), 0, handle.error or handle.result.end)
            frozen = handle.router_input[1]
            outcome = adapter.collect(handle, context)
        self.assertEqual(outcome.status, "ok", outcome.result)
        self.assertEqual(outcome.result["decision"], decision())
        self.assertEqual(outcome.result["correctionCount"], 1)
        self.assertEqual(len(self.native_prompts()), 1)
        self.assertIn("submit_decision", self.native_prompts()[0])
        self.assertTrue(outcome.result["inputVerification"]["unchanged"])
        self.assertNotIn("budget", outcome.result)
        self.assertIsNone(judge_tool_evidence(outcome.result["toolEvidence"], "read",
                                               state_dir=Path(context.environment["HMB_STATE_DIR"])))
        self.assertFalse(frozen.exists(), "a verified private copy is discarded")

    def test_router_rejects_a_changed_frozen_copy_after_native_stop(self):
        self.prepare_fixture()
        document = self.document()
        context = self.review_context(document)
        adapter = DecisionAdapter()
        with mock.patch.object(inline_run, "_inline_live", return_value=nullcontext(None)):
            adapter.prepare(context)
            handle = adapter.start(context)
            self.addCleanup(lambda: handle.terminate(grace_seconds=0.1) if not handle.finished else None)
            self.assertEqual(handle.wait(20), 0, handle.error or handle.result.end)
            self.assertEqual(handle.request.permission, "read")
            self.assertTrue(handle.shutdown_confirmed())
            frozen = handle.router_input[1]
            (frozen / "changed.txt").write_text("tampered after the native turn", encoding="utf-8", newline="\n")
            outcome = adapter.collect(handle, context)
        self.assertEqual(outcome.status, "failed")
        self.assertEqual(outcome.result["code"], "router-input-changed")
        self.assertEqual(outcome.result["inputVerification"]["unchanged"], False)
        self.assertEqual(outcome.result["stopEvidence"]["native"]["shutdownConfirmed"], True)
        self.assertTrue(frozen.exists(), "a changed copy stays available for inspection")


class DshSharedLevelReviewTests(_ReviewCases, DshNativeCase):
    harness = "dsh"
    provider, model, effort = "fake", "m1", "high"

    def prepare_fixture(self):
        self.extra_agent_args = ["--prompt-mode", "final", "--no-answer-chunk"]
        os.environ["HMB_STATE_DIR"] = str(self.base / "state")

    def native_prompts(self):
        return ["".join(part["text"] for part in entry["raw"]["params"]["prompt"])
                for entry in self.agent_log()
                if entry.get("dir") == "in" and entry["raw"].get("method") == "session/prompt"]


class ZcodeSharedLevelReviewTests(_ReviewCases, ZcodeNativeCase):
    harness = "zcode"
    provider, model, effort = "fixture-api", "fixture-model", "low"

    def prepare_fixture(self):
        os.environ["HMB_ZCODE_TEST_CASE"] = "snapshot-read"

    def native_prompts(self):
        trace = json.loads(self.fake.with_name("rpc-trace.json").read_text(encoding="utf-8"))
        return [row["params"]["content"] for row in trace if row["method"] == "session/send"]
