"""Filesystem ownership, independent ledger upgrades and inbound cleanup."""
from contextlib import closing
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import uuid

from hey_my_buddy import workspace
from hey_my_buddy.buddy.node.daemon import NodeRuntime
from hey_my_buddy.buddy.node.ledger import Attempt, Ledger
from hey_my_buddy.checkout_processes import removal_sibling
from hey_my_buddy.errors import BoardError
from hey_my_buddy.private_dirs import ensure_private_dir
from hey_my_buddy.protocol.c4_relay import read_private_json, write_private_json
from hey_my_buddy.protocol.execution import fsync_json
from hey_my_buddy.protocol.workspace_manifest import manifest_ref


class ManagedWorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory(dir=os.environ["HMB_CHECKS_TMPDIR"]))).resolve()
        self.board_state = ensure_private_dir(self.root / "state")
        self.state = self.board_state / "local-node"
        self.node_id, self.board, self.local_board = (str(uuid.uuid4()) for _ in range(3))
        self.grant = {"boardId": self.board, "peerNodeId": self.board, "token": "a" * 64,
                      "peerNodeName": "Fixture board", "pairedAt": "2026-12-29T00:00:00+00:00",
                      "state": "active", "bridgeId": str(uuid.uuid4())}
        ensure_private_dir(self.state)
        config = {"nodeId": self.node_id, "nodeName": "Workspace fixture", "capacity": 2, "boards": {}}
        write_private_json(self.state / "node-config.json", config)

    def node(self):
        node = NodeRuntime(self.state, local_board_id=self.local_board, board_state=self.board_state)
        node._load()
        self.addCleanup(node.ledger.close)
        return node

    def allocation(self, node, allocation_id, label, kind="scratch"):
        return node.workspaces.allocation(node.attempt_state(self.board), self.board, allocation_id, kind,
                                          label, "Complete 标题")

    def test_external_root_has_short_frozen_names_and_preserves_the_parent(self):
        node = self.node()
        parent = self.root / "Data 目录"
        parent.mkdir(mode=0o755)
        mode = parent.stat().st_mode
        independent = parent / "observations.dat"
        independent.write_bytes(b"user-owned contents")
        result = node.workspace_root(path=str(parent))
        self.assertEqual(result["workspaceRoot"], str(parent))
        self.assertTrue(any("scientific" in warning for warning in result["warnings"]))
        expected = parent / "hmb" / ("w-" + "x" * 14 + "-123456") / "work.removing"
        self.assertEqual(result["windowsUtf16Units"], len(str(expected).encode("utf-16-le")) // 2)
        occupied = parent / "hmb" / "s-coastal-resear-000001"
        occupied.mkdir()
        with patch("hey_my_buddy.buddy.node.managed_workspaces.secrets.token_hex",
                   side_effect=["000001", "000002", "000003"]):
            first = self.allocation(node, "ws-" + "1" * 32, "Coastal Research Station")
            second = self.allocation(node, "ws-" + "2" * 32, "全中文 K", "macro")
        self.assertEqual(first.parent.name, "s-coastal-resear-000002")
        self.assertEqual(second.parent.name, "m-000003")
        self.assertEqual(first.name, "work")
        self.assertLessEqual(len(first.parent.name + "/work"), 28)
        marker = read_private_json(first.parent / "owner.json")
        self.assertEqual(marker["title"], "Complete 标题")
        self.assertEqual(marker["projectLabel"], "Coastal Research Station")
        row = node.ledger.managed_workspace(self.board, marker["allocationId"])
        self.assertEqual(row["created_at"], marker["createdAt"])
        self.assertTrue(occupied.is_dir())
        self.assertEqual(parent.stat().st_mode, mode)
        self.assertEqual(independent.read_bytes(), b"user-owned contents")
        with self.assertRaises(BoardError):
            node.workspace_root(path=str(first))
        self.assertIsNone(node.workspace_root(path=None)["workspaceRoot"])
        self.assertEqual(self.allocation(node, marker["allocationId"], "New display"), first)

    def test_root_requires_a_safe_ancestor_chain_and_owned_container(self):
        node = self.node()
        parent = self.root / "parent"
        parent.mkdir()
        foreign = parent / "hmb"
        foreign.mkdir()
        (foreign / "foreign").write_text("keep it")
        with self.assertRaises(BoardError):
            node.workspace_root(path=str(parent))
        self.assertEqual((foreign / "foreign").read_text(), "keep it")
        link = self.root / "linked"
        try:
            link.symlink_to(parent, target_is_directory=True)
        except OSError as error:
            if os.name != "nt":
                raise
            self.skipTest(f"Link creation unavailable: {error}")
        with self.assertRaises(BoardError):
            node.workspace_root(path=str(link / "nested"))
        self.assertFalse((parent / "nested").exists())
        managed = self.root / "managed"
        node.workspace_root(path=str(managed))
        (managed / "hmb" / "r").symlink_to(parent, target_is_directory=True)
        with self.assertRaises(BoardError):
            node.workspaces.git_cache(node.attempt_state(self.board), self.board, "b" * 64, None, None,
                                      create_for="a" * 40)
        self.assertEqual(sorted(entry.name for entry in parent.iterdir()), ["hmb"])

    def test_workspace_root_rejects_real_blackboard_ancestors_and_descendants(self):
        node = self.node()
        roots = [self.root, self.board_state, self.board_state / "workspaces" / "reserved"]
        alias = self.root / "aliased-state"
        try:
            alias.symlink_to(self.board_state, target_is_directory=True)
        except OSError:
            if os.name != "nt":
                raise
        else:
            roots.append(alias / "inside")
        for root in roots:
            with self.subTest(root=root.name), self.assertRaises(BoardError) as refused:
                node.workspace_root(path=str(root))
            self.assertEqual(refused.exception.code, "WORKSPACE_UNSAFE")
            self.assertFalse((root / "hmb").exists())
        self.assertIsNone(node.workspace_root()["workspaceRoot"])

    def test_occupied_workspace_stays_active_until_physical_removal_can_start(self):
        node = self.node()
        node.grant_inbound(self.grant)
        allocation = "ws-" + "8" * 32
        work = self.allocation(node, allocation, "Busy")
        data = work / "keep"
        data.write_bytes(b"keep")
        parent_file = work.parent / "user-file"
        parent_file.write_bytes(b"keep outside work")

        with patch.object(type(work), "rename", side_effect=PermissionError), patch(
                "hey_my_buddy.buddy.node.managed_workspaces.os", SimpleNamespace(name="nt")):
            with self.assertRaises(BoardError) as refused:
                node.cleanup_workspace(self.board, allocation, node.ledger.ledger_id)
            self.assertEqual(refused.exception.code, "WORKSPACE_BUSY")
        self.assertEqual(node.ledger.managed_workspace(self.board, allocation)["state"], "active")
        self.assertEqual(data.read_bytes(), b"keep")
        self.assertFalse(removal_sibling(work).exists())
        if os.name != "nt":
            with patch("hey_my_buddy.buddy.node.managed_workspaces.require_idle_checkout",
                       side_effect=BoardError("NOT_READY", "Fixture cwd is occupied",
                                              reasons=["checkout.process-blockers"])):
                with self.assertRaises(BoardError) as refused:
                    node.cleanup_workspace(self.board, allocation, node.ledger.ledger_id)
                self.assertEqual(refused.exception.code, "WORKSPACE_BUSY")
            self.assertEqual(node.ledger.managed_workspace(self.board, allocation)["state"], "active")
        self.assertEqual(node.cleanup_workspace(self.board, allocation, node.ledger.ledger_id),
                         {"accepted": True, "cleaned": True})
        self.assertFalse(work.exists())
        self.assertEqual(parent_file.read_bytes(), b"keep outside work")

    def test_unmounted_missing_and_replaced_paths_have_distinct_evidence(self):
        node = self.node()
        parent = self.root / "external"
        node.workspace_root(path=str(parent))
        node.grant_inbound(self.grant)
        allocation = "ws-" + "3" * 32
        work = self.allocation(node, allocation, "Hydrodynamics")
        marker = work.parent / "owner.json"
        original = marker.read_bytes()
        marker.write_bytes(original.replace(b"Hydrodynamics", b"Other Project"))
        with self.assertRaises(BoardError):
            self.allocation(node, allocation, "Hydrodynamics")
        self.assertEqual(node.workspaces.inspect(self.board, [allocation])[0]["state"], "unknown")
        with self.assertRaises(BoardError):
            node.cleanup_workspace(self.board, allocation, node.ledger.ledger_id)
        self.assertTrue(work.exists())
        marker.write_bytes(original)

        moved = self.root / "moved"
        work.rename(moved)
        missing = node.workspaces.inspect(self.board, [allocation])[0]
        self.assertEqual((missing["state"], missing["bytes"], missing["missingAtPath"]), ("missing", None, True))
        work.mkdir()
        (work / "unexpected.txt").write_text("preserve this file")
        self.assertEqual(node.workspaces.inspect(self.board, [allocation])[0]["state"], "unknown")
        with self.assertRaises(BoardError):
            node.cleanup_workspace(self.board, allocation, node.ledger.ledger_id)
        self.assertTrue((work / "unexpected.txt").exists())
        (parent / "hmb").rename(self.root / "detached")
        unmounted = node.workspaces.inspect(self.board, [allocation])[0]
        self.assertEqual((unmounted["state"], unmounted["bytes"], unmounted["missingAtPath"]),
                         ("unmounted", None, False))

    def test_windows_removal_name_recovers_only_one_owned_directory(self):
        node = self.node()
        work = self.allocation(node, "ws-" + "6" * 32, "Recovery")
        sibling = removal_sibling(work)
        work.rename(sibling)
        work.mkdir()
        with self.assertRaises(BoardError):
            workspace.recover_owned_removal(work, sibling)
        self.assertTrue(sibling.exists())
        work.rmdir()
        self.assertTrue(workspace.remove_owned_directory(work, sibling))
        self.assertFalse(work.exists())
        self.assertFalse(sibling.exists())

    def test_repair_invalidates_a_node_local_cleanup_plan(self):
        node = self.node()
        node.grant_inbound(self.grant)
        allocation = "ws-" + "4" * 32
        work = self.allocation(node, allocation, "Preserve after re-pair")
        node.revoke_inbound(self.board)
        plan = node.inbound_workspace_leftovers()
        old, = plan["workspaces"]
        node.grant_inbound(self.grant | {"token": "b" * 64})
        self.assertEqual(node.cleanup_inbound_workspace(self.board, allocation, plan["ledgerId"],
                                                        old["authorizationEpoch"]),
                         {"accepted": False, "cleaned": False})
        node.revoke_inbound(self.board)
        self.assertEqual(node.cleanup_inbound_workspace(self.board, allocation, plan["ledgerId"],
                                                        old["authorizationEpoch"]),
                         {"accepted": False, "cleaned": False})
        self.assertTrue(work.exists())
        current, = node.inbound_workspace_leftovers()["workspaces"]
        self.assertEqual(node.cleanup_inbound_workspace(self.board, allocation, plan["ledgerId"],
                                                        current["authorizationEpoch"]),
                         {"accepted": True, "cleaned": True})
        self.assertFalse(work.parent.exists())

    def test_old_ledger_imports_the_original_git_paths_and_leaves_unproved_entries(self):
        state = self.state / "boards" / self.board
        repo = self.root / "repository"
        workspace._git(self.root, "init", str(repo))
        workspace._git(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                       "commit", "-qm", "Base", "--allow-empty")
        project = workspace.ensure_project_id(repo)
        cache = ensure_private_dir(state / "r") / project[:24]
        workspace._git(repo, "clone", "--bare", str(repo), str(cache))
        workspace.ensure_project_id(cache, preferred=project)
        commit = workspace._line(repo, "rev-parse", "HEAD")
        allocation, turn_id = "ws-" + "5" * 32, "ws-" + "7" * 32
        parent = ensure_private_dir(state / "workspaces" / allocation)
        turn_dir = ensure_private_dir(state / "workspaces" / turn_id)
        work = parent / "checkout"
        workspace._git(cache, "worktree", "add", "--detach", "--lock", "--reason",
                       "hey-my-buddy:" + allocation, str(work), commit)
        for identifier, directory in ((allocation, parent), (turn_id, turn_dir)):
            request = {"workspaceId": identifier, "allocationId": allocation, "projectId": project,
                       "inputCommit": commit}
            fsync_json(directory / "request.json", request)
            manifest = {"version": 6, "workspaceId": identifier, "kind": "worktree", "projectId": project,
                        "checkoutRoot": str(work), "inputCommit": commit, "snapshot": {"repositoryPath": str(cache)}}
            manifest["manifestSha256"] = workspace._sha(workspace._json(manifest))
            workspace._write_once(directory / "manifest.json", workspace._json(manifest))

        unknown = ensure_private_dir(state / "workspaces" / ("ws-" + "9" * 32))
        fsync_json(unknown / "request.json", {"kind": "none", "path": str(repo)})
        incomplete = ensure_private_dir(state / "workspaces" / ("ws-" + "a" * 32))
        fsync_json(incomplete / "request.json", {"workspaceId": incomplete.name, "allocationId": incomplete.name,
                                                "projectId": project, "inputCommit": commit})
        key = Attempt(self.board, self.node_id, str(uuid.uuid4()), str(uuid.uuid4()), 1)
        fsync_json(ensure_private_dir(key.directory(self.state) / "files") / "execution-input.json",
                   {"binding": key.fact(), "executionWorkspace": manifest_ref(manifest)})
        ledger_file = self.state / "node.sqlite3"
        old = Ledger(ledger_file, self.node_id, 2)
        old.dispatch(key, key.fact() | {"requestSha256": "a" * 64}, draining=NodeRuntime(self.state).draining)
        old.close()
        with closing(sqlite3.connect(ledger_file)) as db, db:
            db.execute("DROP INDEX dispatch_workspace")
            db.execute("ALTER TABLE dispatches DROP COLUMN workspace_id")
            db.execute("DROP TABLE managed_workspace_turns")
            db.execute("DROP TABLE managed_workspaces")
            db.execute("DROP TABLE unproven_legacy_cache_uses")
            db.execute("DROP TABLE managed_caches")
            db.execute("DROP TABLE managed_workspace_import")
        node = self.node()
        row = dict(node.ledger.managed_workspace(self.board, allocation))
        self.assertEqual(row["work_dir"], str(work))
        self.assertEqual(node.ledger.active_count_for_workspace(self.board, allocation), 1)
        self.assertEqual(node.ledger.get(key)["workspace_id"], allocation)
        self.assertEqual(node.workspaces.cache(self.board, row["cache_id"])["path"], str(cache))
        self.assertIsNone(node.ledger.managed_workspace(self.board, unknown.name))
        self.assertIsNone(node.ledger.managed_workspace(self.board, incomplete.name))
        with node.ledger.connection() as db:
            self.assertEqual(db.execute("SELECT cache_id,workspace_id FROM unproven_legacy_cache_uses")
                             .fetchone()[:], (row["cache_id"], incomplete.name))
        self.assertTrue(repo.is_dir())
        self.assertEqual(workspace._worktree_record(cache, work)["locked"], "hey-my-buddy:" + allocation)
        node.ledger.close()
        reopened = self.node()
        self.assertEqual(dict(reopened.ledger.managed_workspace(self.board, allocation)), row)
