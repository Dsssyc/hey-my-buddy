"""Managed workspaces freeze logical facts without a Git or physical path binding."""
from pathlib import Path
import unittest

from hey_my_buddy.errors import BoardError
from hey_my_buddy.protocol.requests import parse_request
from hey_my_buddy.protocol.turn_input import MANAGED_TURN_INPUT_VERSION
from hey_my_buddy.protocol.workspace_manifest import turn_manifest


class ManagedTurnInputTests(unittest.TestCase):
    def test_managed_turn_rejects_location_and_invalid_authorization(self):
        workspace = {"kind": "macro", "workspaceId": "ws-" + "0" * 32, "access": "write",
                     "integrator": {"role": "host"}}
        turn = {"version": MANAGED_TURN_INPUT_VERSION, "executionWorkspace": workspace}
        self.assertEqual(turn_manifest(Path("."), turn), workspace)
        for invalid in ({"path": "/retired"}, {"manifestSha256": "unused"}, {"kind": "worktree"},
                        {"workspaceId": "other"}, {"access": "full"}, {"accessNote": "unrequested"}):
            with self.subTest(invalid=invalid), self.assertRaises(BoardError):
                turn_manifest(Path("."), {**turn, "executionWorkspace": workspace | invalid})

    def test_all_fixed_result_checkouts_reject_git_input_fields(self):
        for checkout in ("none", "scratch", "macro"):
            request = {"cwd": str(Path.cwd()), "title": "Fixture", "task": "Review", "buddy": "route",
                       "access": "write", "checkout": checkout, "expectedSeconds": 1,
                       "macroTaskId": "standalone"}
            self.assertEqual(parse_request("submit", request, audience="service").checkout, checkout)
            for git_field in ({"inputs": []}, {"writeScope": ["."]}):
                with self.subTest(checkout=checkout, git_field=git_field), self.assertRaises(BoardError):
                    parse_request("submit", request | git_field, audience="service")
