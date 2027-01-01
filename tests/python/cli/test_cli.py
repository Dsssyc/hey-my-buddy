"""ADR-032 CLI surface and public creation requests."""
from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from hey_my_buddy.cli import main as cli
from hey_my_buddy.protocol import transport
from hey_my_buddy.protocol.requests import HOST_REQUESTS, OPERATIONS_REQUESTS, ROLE_REQUESTS


def invoke(method: str, payload: dict, *, document=None) -> tuple[int, dict]:
    output = io.StringIO()
    with contextlib.redirect_stdout(output):
        status = cli.main([method, json.dumps(payload)], credential_document=document)
    return status, json.loads(output.getvalue())


class SurfaceTests(unittest.TestCase):
    def test_public_registry_has_one_canonical_host_loop(self):
        self.assertEqual(set(HOST_REQUESTS), {
            "create", "amend", "submit", "await", "get", "inquire", "continue",
            "accept", "interrupt", "cancel", "console",
        })
        self.assertEqual(set(cli.METHODS), set(HOST_REQUESTS) | set(OPERATIONS_REQUESTS) | set(ROLE_REQUESTS))
        self.assertEqual(set(transport.METHOD_MAP),
                         set(cli.METHODS) - {"await", "install", "paths", "c4-install", "bridge", "autostart"})
        for retired in ("conclude", "decide", "takeover", "reclaim", "goal-amend", "scope-amend",
                        "workspace-resolve", "status", "result", "events", "wait", "watch",
                        "execution-retry", "execution-acknowledge", "wait-capacity"):
            with self.subTest(retired=retired):
                self.assertNotIn(retired, cli.METHODS)
                self.assertNotIn(retired, transport.METHOD_MAP)

    def test_independent_node_commands_are_absent(self):
        for command in ("node-init", "node-run", "node-rotate-key", "node-stop"):
            self.assertNotIn(command, cli.METHODS)

    def test_c4_status_is_local_and_does_not_contact_the_service(self):
        with mock.patch("hey_my_buddy.install.c4_install.status", return_value={"available": False}) as status, \
                mock.patch.object(cli, "_call_service", side_effect=AssertionError("must not call")):
            code, result = invoke("c4-install", {"action": "status"})
        self.assertEqual(code, 0)
        self.assertFalse(result["available"])
        status.assert_called_once_with()

    def test_bridge_status_is_local_and_never_creates_a_board(self):
        with tempfile.TemporaryDirectory() as directory, \
                mock.patch.object(cli, 'get_state_dir', return_value=Path(directory)), \
                mock.patch.object(cli, '_call_service', side_effect=AssertionError('must not call')):
            code, result = invoke('bridge', {'action': 'status'})
            self.assertEqual(code, 0)
            self.assertEqual(result['state'], 'stopped')
            self.assertFalse((Path(directory) / 'board.sqlite3').exists())

    def test_autostart_validates_local_requests_and_refuses_execution_credentials(self):
        with tempfile.TemporaryDirectory() as directory:
            state = Path(directory) / "absent-state"
            with mock.patch.object(cli, "get_state_dir", return_value=state), \
                    mock.patch.object(cli, "_call_service", side_effect=AssertionError("must not call")), \
                    mock.patch("hey_my_buddy.install.autostart.status", return_value={"supported": False}) as status, \
                    mock.patch("hey_my_buddy.install.autostart.enable", return_value={"enabled": True}) as enable, \
                    mock.patch("hey_my_buddy.install.autostart.disable", return_value={"enabled": False}) as disable:
                self.assertEqual(invoke("autostart", {})[0], 0)
                status.assert_called_once_with(state_dir=state, backend=None)
                for action, call, expected in (("enable", enable, True), ("disable", disable, False)):
                    code, result = invoke("autostart", {"action": action})
                    self.assertEqual((code, result["enabled"]), (0, expected))
                    call.assert_called_once_with(state_dir=state, backend=None)
                for params in ({"action": "restart"}, {"action": 1}, {"enabled": True}):
                    code, result = invoke("autostart", params)
                    self.assertEqual((code, result["error"]["code"]), (1, "INVALID_ARGUMENT"))
                document = {"token": "private", "stateDir": str(state), "taskId": "worker"}
                code, result = invoke("autostart", {}, document=document)
                self.assertEqual((code, result["error"]["code"]), (1, "FORBIDDEN"))
                status.assert_called_once()
                self.assertFalse(state.exists())

    def test_mesh_operations_are_owner_commands(self):
        operations = {"mesh-configure", "mesh-invite", "mesh-invite-revoke", "mesh-pair",
                      "inbound-list", "inbound-stop", "inbound-revoke"}
        self.assertLessEqual(operations, set(OPERATIONS_REQUESTS))
        for retired in ("mesh-link", "mesh-join", "mesh-complete", "mesh-requests",
                        "mesh-approve", "mesh-reject", "mesh-discover"):
            self.assertNotIn(retired, OPERATIONS_REQUESTS)
            self.assertNotIn(retired, cli.METHODS)
            self.assertNotIn(retired, transport.METHOD_MAP)
        document = {"token": "private", "stateDir": "/private/board", "taskId": "worker"}
        with mock.patch.object(cli, "_call_service", side_effect=AssertionError("must not call")):
            for operation in operations:
                with self.subTest(operation=operation):
                    status, result = invoke(operation, {}, document=document)
                    self.assertEqual(status, 1)
                    self.assertEqual(result["error"]["code"], "FORBIDDEN")

    def test_private_observation_routes_do_not_become_cli_methods(self):
        self.assertEqual(transport.INTERNAL_METHOD_MAP["task_observe"], "task_observe")
        self.assertNotIn("task_wait", transport.INTERNAL_METHOD_MAP)
        self.assertNotIn("events_wait", transport.INTERNAL_METHOD_MAP)
        for name in ("task_get", "task_result", "task_observe", "task_wait", "events_read", "events_wait", "workflow_get"):
            self.assertNotIn(name, cli.METHODS)

    def test_role_only_names_require_an_execution_credential_before_rpc(self):
        with mock.patch.object(cli, "_call_service", side_effect=AssertionError("must not call")):
            status, result = invoke("suggest", {"body": "check the file"})
        self.assertEqual(status, 1)
        self.assertEqual(result["error"]["code"], "FORBIDDEN")

    def test_relocate_is_an_operation_and_execution_credentials_cannot_call_it(self):
        self.assertIn("relocate", OPERATIONS_REQUESTS)
        self.assertNotIn("relocate", HOST_REQUESTS)
        self.assertNotIn("relocate", ROLE_REQUESTS)
        self.assertEqual(transport.METHOD_MAP["relocate"], "project_relocate")
        document = {"token": "private", "stateDir": "/private/board", "taskId": "worker"}
        with mock.patch.object(cli, "_call_service", side_effect=AssertionError("must not call")):
            status, result = invoke("relocate", {"cwd": "/new/location"}, document=document)
        self.assertEqual(status, 1)
        self.assertEqual(result["error"]["code"], "FORBIDDEN")


class CreationRequestTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        state = self.root / "private-state"
        state.mkdir()
        state_patch = mock.patch.object(cli, "get_state_dir", return_value=state)
        state_patch.start()
        self.addCleanup(state_patch.stop)

    def test_create_sends_one_validated_public_request(self):
        calls = []
        def service(method, params, state_dir):
            calls.append((method, dict(params)))
            return {"macroTaskId": "mt-1", "status": "open", "actions": ["amend", "submit", "get"]}
        with mock.patch.object(cli, "_call_service", side_effect=service):
            status, result = invoke("create", {"cwd": str(self.root), "title": "  Analysis  ", "goal": "Compare outputs"})
        self.assertEqual(status, 0, result)
        self.assertEqual(calls, [("create", {"cwd": str(self.root), "title": "Analysis", "goal": "Compare outputs"})])
        self.assertEqual(result["actions"], ["amend", "submit", "get"])

    def test_mesh_pair_sends_link_and_rejects_direction_override(self):
        request = {"target": "hmb-pair://invitation"}
        with mock.patch.object(cli, "_call_service", return_value={"status": "complete"}) as service:
            status, result = invoke("mesh-pair", request)
        self.assertEqual(status, 0, result)
        service.assert_called_once_with("mesh-pair", request, self.root / "private-state")
        with mock.patch.object(cli, "_call_service", side_effect=AssertionError("must not call")):
            status, result = invoke("mesh-pair", request | {"bidirectional": True})
        self.assertEqual((status, result["error"]["code"]), (1, "INVALID_ARGUMENT"))

    def test_mesh_invite_rejects_a_mesh_toggle(self):
        with mock.patch.object(cli, "_call_service", side_effect=AssertionError("must not call")):
            status, result = invoke("mesh-invite", {"includeMesh": True})
        self.assertEqual(status, 1)
        self.assertEqual(result["error"]["code"], "INVALID_ARGUMENT")

    def test_mesh_invite_direction_and_revoke_reach_service(self):
        invite_id = '00000000-0000-4000-8000-000000000001'
        with mock.patch.object(cli, "_call_service", return_value={"ok": True}) as service:
            status, _ = invoke("mesh-invite", {"direction": "bidirectional"})
            self.assertEqual(status, 0)
            service.assert_called_with("mesh-invite", {"direction": "bidirectional"}, self.root / "private-state")
            status, _ = invoke("mesh-invite-revoke", {"inviteId": invite_id})
            self.assertEqual(status, 0)
            service.assert_called_with("mesh-invite-revoke", {"inviteId": invite_id}, self.root / "private-state")

    def test_cooling_clear_cli_accepts_exact_service_and_group_selectors(self):
        group = {"requestId": "clear-group", "groupId": "group-id"}
        service = {"requestId": "clear-model", "harness": "antigravity", "provider": "google",
                   "nodeId": "node-id", "model": "Claude / Sonnet"}
        self.assertEqual(transport.METHOD_MAP["cooling-clear"], "cooling_clear")
        self.assertNotIn("quota-redetect", cli.METHODS)
        with mock.patch.object(cli, "_call_service", return_value={"cleared": True}) as call:
            for payload in (group, service):
                status, reply = invoke("cooling-clear", payload)
                self.assertEqual(status, 0, reply)
                self.assertEqual(call.call_args.args[:2], ("cooling-clear", payload))
            call.reset_mock()
            for payload in (group | {"model": service["model"]}, {"requestId": "no-provider", "harness": "dsh"}):
                status, reply = invoke("cooling-clear", payload)
                self.assertEqual(status, 1, reply)
                self.assertEqual(reply["error"]["code"], "INVALID_ARGUMENT")
            call.assert_not_called()

    def test_relocate_sends_only_the_validated_cwd(self):
        response = {"project": {"id": "project", "kind": "git", "path": str(self.root), "label": self.root.name}}
        with mock.patch.object(cli, "_call_service", return_value=response) as service:
            status, result = invoke("relocate", {"cwd": str(self.root), "output": "full"})
        self.assertEqual(status, 0)
        self.assertEqual(result["project"], response["project"])
        service.assert_called_once_with("relocate", {"cwd": str(self.root)}, self.root / "private-state")

    def test_standalone_submit_sends_one_validated_public_request(self):
        calls = []
        def service(method, params, state_dir):
            calls.append((method, dict(params)))
            return {"runId": "run-1", "status": "queued", "actions": ["await", "inquire", "cancel"]}
        packet = {"cwd": str(self.root), "macroTaskId": "standalone", "title": "  Review  ",
                  "task": "  Read the changes  ", "buddy": "route", "checkout": "existing", "access": "read",
                  "inputs": [], "expectedSeconds": 600}
        with mock.patch.object(cli, "_call_service", side_effect=service):
            status, result = invoke("submit", packet)
        self.assertEqual(status, 0, result)
        self.assertEqual(calls, [("submit", {**packet, "title": "Review"})])

    def test_lead_submit_sends_one_validated_scoped_request(self):
        calls = []
        def service(method, params, state_dir):
            calls.append((method, dict(params)))
            return {"runId": "child", "status": "queued", "actions": ["await"]}
        packet = {"cwd": str(self.root), "title": "Child", "task": "Do the work",
                  "buddy": "local / dsh / provider / model / off", "checkout": "existing", "access": "read",
                  "inputs": [], "expectedSeconds": 300}
        document = {"token": "private", "stateDir": str(self.root), "taskId": "lead-run"}
        with mock.patch.object(cli, "_call_service", side_effect=service):
            status, _ = invoke("submit", packet, document=document)
        self.assertEqual(status, 0, _)
        self.assertEqual(calls, [("submit", {**packet, "credential": "private"})])

    def test_get_prints_each_buddy_identity_as_one_copyable_name(self):
        identity = {"nodeAlias": "local", "harness": "dsh", "provider": "deepseek-official", "model": "deepseek-flash", "effort": "off"}
        name = "local / dsh / deepseek-official / deepseek-flash / off"
        response = {"runId": "run-1", "state": "executing", "buddy": identity,
                    "microTask": {"task": "t"}, "currentTurn": {"buddy": identity}}
        for output in ("brief", "full"):
            with self.subTest(output=output), mock.patch.object(cli, "_call_service", return_value=response):
                status, result = invoke("get", {"runId": "run-1", "output": output})
            self.assertEqual(status, 0, result)
            self.assertEqual(result["buddy"], name)
            self.assertEqual(result["currentTurn"]["buddy"], name)


if __name__ == "__main__":
    unittest.main()
