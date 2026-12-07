"""The permission levels as the driver applies them: launch flags, mode, allowances and facts.

Antigravity CLI 1.5.22 (macOS) is the observed form behind ADR-037 decision 5. The Worker
carrier never runs at ``none``; the Router's ``none`` and ``read`` scopes have their own cases
in the run-seam suite. Every case here is a real process over the fake ``agy``.
"""
from __future__ import annotations

import unittest

from buddy.harnesses.antigravity.support import AntigravityRunCase
from hey_my_buddy.buddy.harnesses.antigravity import native_run
from hey_my_buddy.json_codec import canonical_json
from hey_my_buddy.buddy.roles import run_execution
from hey_my_buddy.buddy.roles.run_observers import worker_observer


class WorkerPermissionLevelTests(AntigravityRunCase):
    def setUp(self):
        super().setUp()
        self.login()
        self.scenario = "permissions"

    def turn(self, level):
        request, bound, _mount = self.worker_request(level=level)
        result = native_run.run(request, observer=worker_observer, services=bound.services,
                                cancelled=lambda: False)
        return request, result

    def tools(self):
        """Every native tool of the turn, by its canonical name, with whether the client let it run."""
        return [(row["name"], row["allowed"]) for row in self.agent_events("native-tool")]

    def titles(self):
        """The human summaries the agent wrote beside those names."""
        return [row["title"] for row in self.agent_events("native-tool")]

    def test_read_runs_the_default_mode_and_refuses_all_but_the_mounted_tools(self):
        _request, result = self.turn("read")
        self.assertEqual(result.end.status, "ok", result.end.message)
        # The three refused requests are attention, so the turn cannot complete as done work.
        self.assertEqual(result.value.parsed.value["disposition"], "attention")
        self.assertEqual(self.agent_events("launch-face")[0]["flags"], [])
        self.assertEqual([entry["value"] for entry in self.agent_events("config-set") if entry["configId"] == "mode"],
                         ["default"])
        self.assertEqual(result.effective_policy.tools.requested.value,
                         {"mode": "default", "sandboxLaunched": False, "dangerouslySkipPermissions": False})
        self.assertEqual(self.tools(), [("read_file", True), ("write_file", False), ("run_command", False),
                                        ("write_file", False)])
        self.assertEqual(self.titles(), ["File probe.txt", "File inside.txt", "echo inside", "File native.txt"])
        self.assertEqual(result.native_requests.permission_denials, 3)
        self.assertEqual(result.native_requests.unsupported_methods, ())
        # The refusals are recorded under the canonical names; the command line stayed out.
        facts = run_execution._worker_facts(result)
        self.assertFalse(run_execution._worker_reports(result, facts))
        self.assertEqual(facts["nativeAttention"]["requests"], 3)
        self.assertEqual(facts["nativeAttention"]["last"]["basis"], "reject_once")
        self.assertNotIn("echo inside", canonical_json(result.activity.value))
        self.assertIs(result.continuation.resumable, True)

    def test_write_with_auto_runs_the_sandbox_flag_and_admits_the_mounted_tools_alone(self):
        _request, result = self.turn("write")
        self.assertEqual(result.end.status, "ok", result.end.message)
        self.assertEqual(result.value.parsed.value["disposition"], "completed")
        self.assertEqual(self.agent_events("launch-face")[0]["flags"], ["--sandbox"])
        self.assertEqual([entry["value"] for entry in self.agent_events("config-set") if entry["configId"] == "mode"],
                         ["auto"])
        self.assertEqual(result.effective_policy.tools.requested.value,
                         {"mode": "auto", "sandboxLaunched": True, "sandboxAvailable": True,
                          "dangerouslySkipPermissions": False})
        # Under ``auto`` the agent asks for nothing; the outside write is why the level is a
        # convention and not an enforced boundary.
        self.assertEqual(self.tools(), [("read_file", True), ("write_file", True), ("run_command", True),
                                        ("write_file", True)])
        self.assertEqual(self.agent_events("permission-answer"), [])
        self.assertEqual(result.native_requests.permission_denials, 0)
        facts = run_execution._worker_facts(result)
        self.assertFalse(run_execution._worker_reports(result, facts))
        self.assertEqual(facts["nativeAttention"], {"requests": 0, "last": None})

    def test_write_without_auto_falls_back_to_accept_edits_with_workspace_bound_allowances(self):
        self.extra_agent_args = ["--no-auto-mode"]
        _request, result = self.turn("write")
        self.assertEqual(result.end.status, "ok", result.end.message)
        # The refused outside write is attention: the turn cannot complete as done work.
        self.assertEqual(result.value.parsed.value["disposition"], "attention")
        self.assertEqual(self.agent_events("launch-face")[0]["flags"], ["--sandbox"])
        self.assertEqual(self.agent_events("launch-face")[0]["modes"],
                         ["default", "accept-edits", "plan"])
        self.assertEqual([entry["value"] for entry in self.agent_events("config-set") if entry["configId"] == "mode"],
                         ["accept-edits"])
        self.assertEqual(result.effective_policy.tools.requested.value,
                         {"mode": "accept-edits", "sandboxLaunched": True, "sandboxAvailable": False,
                          "dangerouslySkipPermissions": False})
        # The inside write and the command are allowed; the outside write is refused.
        self.assertEqual(self.tools(), [("read_file", True), ("write_file", True), ("run_command", True),
                                        ("write_file", False)])
        self.assertEqual(result.native_requests.permission_denials, 1)
        # Each question carried the tool's canonical name under a human summary; the write
        # named its target twice, as the PascalCase ``Path`` and again as its location.
        command, outside = self.agent_events("permission-answer")
        self.assertEqual([(row["toolCall"]["name"], row["toolCall"]["title"], row["allowed"])
                          for row in (command, outside)],
                         [("run_command", "echo inside", True), ("write_file", "File native.txt", False)])
        self.assertEqual(command["toolCall"]["rawInput"],
                         {"CommandLine": "echo inside", "WaitMsBeforeAsync": 5000, "toolSummary": "Echo inside"})
        self.assertEqual(outside["toolCall"]["rawInput"], {"Content": "after", "Path": "/outside/native.txt"})
        self.assertEqual(outside["toolCall"]["locations"], [{"path": "/outside/native.txt"}])

    def test_a_mode_readback_that_names_another_mode_fails_the_run(self):
        self.extra_agent_args = ["--fact-case", "mode-readback-mismatch"]
        _request, result = self.turn("write")
        # The level's enforcement is the mode the session runs, so an unconfirmed
        # switch is never reported as the requested level.
        self.assertEqual(result.end.status, "error")
        self.assertEqual(result.end.reason_code, "configuration-mismatch", result.end.message)
        self.assertNotIn("session/prompt", self.methods())
        self.assertIs(result.model_responded, False)
        self.assertIs(result.native_request_sent, False)
        self.assertIs(result.continuation.resumable, False)
        self.assertEqual(result.stop_evidence.native.group_state, "gone")

    def test_full_skips_permissions_and_the_sandbox_flag(self):
        _request, result = self.turn("full")
        self.assertEqual(result.end.status, "ok", result.end.message)
        self.assertEqual(result.value.parsed.value["disposition"], "completed")
        self.assertEqual(self.agent_events("launch-face")[0]["flags"], ["--dangerously-skip-permissions"])
        # The mode is not switched: the agent itself was started with permissions skipped.
        self.assertEqual([entry for entry in self.agent_events("config-set") if entry["configId"] == "mode"], [])
        self.assertEqual(result.effective_policy.tools.requested.value,
                         {"dangerouslySkipPermissions": True, "sandboxLaunched": False})
        self.assertEqual(self.tools(), [("read_file", True), ("write_file", True), ("run_command", True),
                                        ("write_file", True)])
        self.assertEqual(self.agent_events("permission-answer"), [])
        self.assertEqual(result.native_requests.permission_denials, 0)


if __name__ == "__main__":
    unittest.main()
