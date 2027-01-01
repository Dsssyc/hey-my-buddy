"""Exercise the ZCode session-opening paths with a controlled startup clock."""

import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest import mock

from hey_my_buddy.buddy.harnesses.run_contract import (
    PrivateStatePaths, RunBudget, RunBuddy, RunContinuation, RunIdentity, RunRequest, SnapshotQueryMount,
)
from hey_my_buddy.buddy.harnesses.zcode import native_run
from hey_my_buddy.buddy.roles.snapshot_mcp import publish_mcp_ready
from hey_my_buddy.buddy.roles.turn_io import private_json


class ConfigurationReached(Exception):
    pass


class McpReadinessTests(unittest.TestCase):
    def exercise(self, carrier, case, expected, elapsed):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            config = root / "private-mcp.json"
            marker = root / "mcp-ready.json"
            worker = carrier != "router"
            resuming = carrier == "resume"
            mounted = case != "unmounted"
            identifier = "fixture-root"
            workspace = {"workspacePath": str(root)}
            spec = {"provider": "fixture-api", "model": "fixture-model", "effort": "low"}
            schema = {"type": "object"}
            request = RunRequest(
                harness="zcode", identity=RunIdentity(task_id="task", attempt_id="attempt", generation=1,
                                                      invocation_id="invocation"),
                buddy=RunBuddy(**spec), cwd=str(root), permission="write" if worker else "none",
                input_text="Fixture prompt", output_schema=schema, budget=RunBudget(timeout_seconds=5),
                private_state=PrivateStatePaths(state_dir=str(root), invocation_root=str(root), native_root=str(root)),
                session_record_path=str(root / "session.jsonl"),
                continuation=RunContinuation(mode="native-session", previous_session_id=identifier) if resuming else None,
                snapshot_query=SnapshotQueryMount(config_path=str(config), tool_names=("query_task",))
                if mounted and not worker else None,
            )
            if resuming:
                binding = root / (hashlib.sha256(identifier.encode()).hexdigest() + ".json")
                private_json(binding, {"taskId": "task", "sessionId": identifier, "cwd": str(root), "buddy": spec})
            connection = mock.Mock()
            connection.deadline = 0.07 if case == "total-deadline" else 5.0
            connection.cancelled.is_set.return_value = False
            clock = 0.0
            methods = []
            outcome = native_run._CarrierOutcome()

            def telemetry(session, failed):
                connection.observe({"method": "process/mcpTelemetry", "params": {
                    "kind": "session_startup", "sessionId": session, "failedCount": failed}}, 1)

            def call(method, params):
                methods.append(method)
                self.assertEqual(method, "session/resume" if resuming else "session/create")
                self.assertEqual(bool(params["mcpServers"]), mounted)
                self.assertIsNone(outcome.evidence)
                if case in ("early-startup", "startup-failure", "startup-failure-delayed-ready", "grace-expiry"):
                    telemetry(identifier, int(case in ("startup-failure", "startup-failure-delayed-ready")))
                elif case == "foreign-failure":
                    telemetry("other-session", 1)
                return {"session": {"sessionId": identifier, "sessionKind": "interactive", "workspace": workspace}}

            def pump(*, wait_seconds):
                nonlocal clock
                self.assertLessEqual(wait_seconds, 0.02)
                self.assertIsNone(outcome.evidence)
                clock += wait_seconds
                if case == "later-startup" and clock >= 0.02:
                    telemetry(identifier, 0)
                if case in ("delayed", "early-startup", "later-startup", "foreign-failure",
                            "startup-failure-delayed-ready") and clock >= 0.06:
                    publish_mcp_ready(root)
                if case == "cancelled":
                    connection.cancelled.is_set.return_value = True

            def configure(*_args, session_id, **_kwargs):
                self.assertEqual(session_id, identifier)
                self.assertIs(marker.is_file(), mounted)
                self.assertIsNone(outcome.evidence)
                raise ConfigurationReached

            connection.call.side_effect = call
            connection.pump.side_effect = pump
            facts = native_run._RunFacts()
            args = dict(connection=connection, request=request, workspace=workspace, facts=facts,
                        classifier=native_run._Classifier(facts), state=native_run._RunState(),
                        tools=mock.Mock(), notify=mock.Mock(), outcome=outcome, session=None)
            if worker:
                drive = native_run._micro_task_turn
                services = SimpleNamespace(mount=SimpleNamespace(
                    mcp_servers=(dict(name="private"),), bridge_config_path=str(config)), inquiry=None, live=None)
                args.update(services=services, spawn=None, invocation_root=root, native_root=root)
            else:
                drive = native_run._final_message_rounds
                args.update(no_tool=True)
            with mock.patch.object(native_run, "time", SimpleNamespace(monotonic=lambda: clock)), \
                    mock.patch.object(native_run, "_MCP_READY_TIMEOUT", 0.30), \
                    mock.patch.object(native_run, "_MCP_STARTUP_GRACE", 0.10), \
                    mock.patch.object(native_run, "_configure_root", side_effect=configure) as configured:
                if expected is None:
                    with self.assertRaises(ConfigurationReached):
                        drive(**args)
                    configured.assert_called_once()
                else:
                    with self.assertRaises(native_run.NativeError) as failure:
                        drive(**args)
                    self.assertEqual(failure.exception.code, expected)
                    configured.assert_not_called()
            self.assertEqual(methods, ["session/resume" if resuming else "session/create"])
            self.assertAlmostEqual(clock, elapsed)

    def test_router_and_worker_create_and_resume_wait_before_configuration(self):
        for carrier in ("router", "create", "resume"):
            for case, expected, elapsed in (
                ("delayed", None, 0.06),
                ("early-startup", None, 0.06),
                ("later-startup", None, 0.06),
                ("foreign-failure", None, 0.06),
                ("startup-failure-delayed-ready", None, 0.06),
                ("startup-failure", "mcp-startup-failed", 0.10),
                ("grace-expiry", "mcp-ready-timeout", 0.10),
                ("never-ready", "mcp-ready-timeout", 0.30),
                ("total-deadline", "timeout", 0.07),
                ("cancelled", "cancelled", 0.02),
            ):
                with self.subTest(carrier=carrier, case=case):
                    self.exercise(carrier, case, expected, elapsed)

    def test_unmounted_router_session_does_not_wait(self):
        self.exercise("router", "unmounted", None, 0.0)


if __name__ == "__main__":
    unittest.main()
