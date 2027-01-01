"""Help for the node's local workspace-root operation."""
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from hey_my_buddy.cli.cli_help import render
from hey_my_buddy.protocol.requests import dump_request, parse_request
from hey_my_buddy.protocol.transport import call_service
from support import BoardTestCase


class NodeWorkspaceRootHelpTests(unittest.TestCase):
    def test_workspace_root_help_and_nullable_path_are_exposed_to_operations(self):
        self.assertNotIn("node-workspace-root", render([]))
        self.assertIn("node-workspace-root", render(["operations"]))
        detail = render(["operations", "node-workspace-root"])
        self.assertIn("path (optional)", detail)
        self.assertIn("pass null to restore the default", detail)
        for params in ({}, {"path": None}):
            parsed = parse_request("node_workspace_root", params, audience="service")
            self.assertEqual(dump_request(parsed), params)

class NodeWorkspaceRootCLITests(BoardTestCase):
    def test_local_service_reads_sets_and_restores_the_workspace_root(self):
        root = Path(self.enterContext(TemporaryDirectory(dir=os.environ.get("HMB_CHECKS_TMPDIR")))).resolve() / "custom-root"
        root.mkdir()
        with self.daemon():
            def root_command(**params):
                return call_service("node-workspace-root", params, state_dir=self.directory)

            default = root_command()
            self.assertIsNone(default["workspaceRoot"])
            self.assertTrue(default["defaultRoot"].endswith("workspaces"))
            self.assertEqual(root_command(path=str(root))["workspaceRoot"], str(root))
            self.assertTrue((root / "hmb" / "container.json").is_file())
            self.assertEqual(root_command()["workspaceRoot"], str(root))
            self.assertEqual(root_command(path=None), default)
