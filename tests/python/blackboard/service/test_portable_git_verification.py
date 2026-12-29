"""Portable workspace boundaries against real Git objects on a private Board."""
from hashlib import sha256
import json
from pathlib import Path
import tarfile
from types import SimpleNamespace
from unittest.mock import Mock, patch

from hey_my_buddy import workspace
from hey_my_buddy.blackboard.service.portable_dispatch import _bundle
from hey_my_buddy.blackboard.service.portable_result import import_seal, project_report
from hey_my_buddy.buddy.node.ledger import Ledger
from hey_my_buddy.buddy.node.managed_workspaces import ManagedWorkspaces
from hey_my_buddy.buddy.node.workspace import _materialize, portable_seal
from hey_my_buddy.buddy.roles import router_input
from hey_my_buddy.errors import BoardError
from hey_my_buddy.portable_workspace import preflight_tree
from hey_my_buddy.private_files import read_bytes
from hey_my_buddy.protocol.workspace_manifest import read_record_reference
from support import BoardTestCase


class PortableGitVerificationTests(BoardTestCase):
    def repository(self, name):
        root = self.workdir(name)
        workspace._git(root, "init", "-q")
        workspace._git(root, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                       "commit", "-qm", "Base", "--allow-empty")
        return root

    @staticmethod
    def object_set(repository):
        return set(workspace._line(repository, "cat-file", "--batch-all-objects",
                                   "--batch-check=%(objectname)").splitlines())

    def test_preflight_rejects_component_collisions_and_windows_names(self):
        repo = self.repository("preflight")
        oid = workspace._line(repo, "hash-object", "-w", "--stdin", data=b"fixture")
        subtree_a = workspace._line(repo, "mktree", "-z", data=f"100644 blob {oid}\ta.txt\0".encode())
        subtree_b = workspace._line(repo, "mktree", "-z", data=f"100644 blob {oid}\tb.txt\0".encode())
        entries = [f"040000 tree {subtree_a}\tFoo", f"040000 tree {subtree_b}\tfoo",
                   f"100644 blob {oid}\tBar.txt", f"100644 blob {oid}\tbar.txt"]
        windows_paths = ["CON", "NUL.txt", "LPT8.bin", "COM1", "trail.", "trail ", "bad:name", "control\x1f"]
        entries += [f"100644 blob {oid}\t{path}" for path in windows_paths]
        entries.append(f"120000 blob {oid}\tlink")
        tree = workspace._line(repo, "mktree", "-z", data="\0".join(entries).encode() + b"\0")
        preflight_tree(repo, tree, "Linux", "aarch64")
        collisions = {"Foo/a.txt", "foo/b.txt", "Bar.txt", "bar.txt"}
        for platform, offending in (("Darwin", collisions), ("win32", collisions | set(windows_paths) | {"link"})):
            with self.subTest(platform=platform), self.assertRaises(BoardError) as raised:
                preflight_tree(repo, tree, platform, "AMD64")
            self.assertEqual(raised.exception.code, "WORKSPACE_TREE_UNREPRESENTABLE")
            self.assertEqual(set(raised.exception.details["paths"]), offending)

    def manifest(self, source, *, scope=None):
        return workspace.prepare(self.directory, "portable-verification", {
            "kind": "worktree", "cwd": str(source), "access": "write", "writeScope": scope or ["."],
            "base": {"kind": "working-tree"}, "integrator": {"role": "host"},
        }, portable_target={"platform": "Linux", "arch": "aarch64"})

    def test_bundle_only_transfers_objects_missing_from_a_known_base(self):
        source = self.repository("bundle-source")
        base = workspace._line(source, "rev-parse", "HEAD")
        (source / "new.dat").write_bytes(b"\x00\x01")
        workspace._git(source, "add", "--", "new.dat")
        manifest = self.manifest(source)
        binding = {"boardId": "fixture-board", "nodeId": "fixture-node"}
        client = Mock()
        client.call.return_value = {"commits": [base, "f" * 40], "cacheId": "b1dd8730-bd6b-47e6-98ff-90966dd1bb68"}
        bundle = self.directory / "input.bundle"
        meta = _bundle(client, binding, manifest, bundle, {"projectLabel": source.name, "title": "Bundle fixture"})
        client.call.assert_called_once_with("repo_refs", binding | {"projectId": manifest["projectId"],
                                                                     "allocationId": manifest["workspaceId"]})
        self.assertEqual(meta["cacheId"], client.call.return_value["cacheId"])
        with bundle.open("rb") as stream:
            header = stream.read().split(b"\n\n", 1)[0].splitlines()
        self.assertTrue(any(line.startswith(b"-" + base.encode() + b" ") for line in header))
        self.assertEqual(meta["sha256"], sha256(bundle.read_bytes()).hexdigest())
        remote = self.workdir("bundle-cache")
        workspace._git(remote, "init", "--bare")
        with self.assertRaises(BoardError):
            workspace._git(remote, "bundle", "verify", str(bundle))
        workspace._git(remote, "fetch", str(source), base)
        workspace._git(remote, "bundle", "verify", str(bundle))
        workspace._git(remote, "bundle", "unbundle", str(bundle))
        self.assertEqual(workspace._git(remote, "show", manifest["inputCommit"] + ":new.dat"), b"\x00\x01")

    def test_node_workspace_cleanup_replays_without_a_board_checkout(self):
        source = self.repository("cleanup-source")
        manifest = self.manifest(source)
        client = Mock()
        client.call.return_value = {"commits": [], "cacheId": None}
        node = self.workdir("node-state")
        bundle = self.directory / "workspace.bundle"
        metadata = _bundle(client, {"boardId": "board", "nodeId": "node"}, manifest, bundle,
                           {"projectLabel": source.name, "title": "Cleanup fixture"})
        key = SimpleNamespace(board_id="board", attempt_id="attempt-fixture")
        ledger = Ledger(node / "node.sqlite3", "node", 1)
        self.addCleanup(ledger.close)
        managed = ManagedWorkspaces(node, ledger, dict)
        transfer = self.directory / "node-input.tar"
        with tarfile.open(transfer, "w") as archive:
            archive.add(bundle, arcname="workspace.bundle")
        with tarfile.open(transfer) as archive:
            materialized = _materialize(managed, key, node, metadata, archive, archive.getmember("workspace.bundle"))
        checkout = node / "workspaces" / Path(materialized["checkoutRoot"]).parent.name / "work"
        self.assertEqual(materialized["checkoutRoot"], str(checkout))
        self.assertTrue(checkout.is_dir())
        row = managed.ledger.managed_workspace("board", manifest["workspaceId"])
        self.assertTrue(managed.remove(row, check_idle=True))
        self.assertTrue(managed.remove(row, check_idle=True))
        self.assertFalse(checkout.exists())
        self.assertEqual(workspace._line(source, "rev-parse", manifest["snapshot"]["inputRef"]),
                         manifest["inputCommit"])

    def fixture_seal(self, *, outside=False, unrelated=False):
        source = self.repository("seal-source")
        manifest = self.manifest(source, scope=["allowed"] if outside else None)
        node = self.workdir("seal-node")
        workspace._git(node, "clone", "--bare", str(source), "repo.git")
        repo = node / "repo.git"
        before = manifest["inputCommit"]
        path = "outside" if outside else "allowed"
        oid = workspace._line(repo, "hash-object", "-w", "--stdin", data=b"unique received bytes\x00")
        tree = workspace._tree(repo, {path: ("100644", oid)}, state_dir=self.directory)
        commit = (workspace._line(repo, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                                  "commit-tree", tree, data=b"Unrelated root\n") if unrelated else
                  workspace._commit_tree(repo, tree, before, "Portable result"))
        workspace._pin(repo, "refs/heads/result", commit)
        binding = {"taskId": "task-fixture", "attemptId": "attempt-fixture"}
        retained = self.workdir("retained-seal")
        patch = workspace._diff(repo, before, commit)
        (retained / "output.patch").write_bytes(patch)
        output = {"workspaceId": manifest["workspaceId"], **binding, "baseCommit": manifest["baseCommit"],
                  "inputCommit": before, "commit": commit, "tree": tree, "commitKind": "worker",
                  "changedPaths": [path], "diffPath": str(retained / "output.patch"),
                  "ref": "refs/heads/result", "diffSha256": sha256(patch).hexdigest(),
                  "includedUntracked": [], "snapshot": {"excludedChangedPaths": [], "scopeViolations": [],
                                                        "indexSha256": "0" * 64, "observationSha256": "0" * 64}}
        reference = portable_seal({"snapshot": {"repositoryPath": str(repo)}}, output, partial=False)
        return SimpleNamespace(source=source, manifest=manifest, binding=binding, retained=retained,
                               reference=reference, original_commit=before, output=commit)

    def verify(self, case):
        return import_seal(self.directory, case.manifest, case.binding, case.retained, case.reference,
                           partial=False, original_commit=case.original_commit)

    def test_verified_objects_can_be_published_locally(self):
        case = self.fixture_seal()
        record = read_record_reference(self.directory, self.verify(case))
        self.assertEqual(record["commit"], case.output)
        self.assertEqual(workspace._git(case.source, "show", case.output + ":allowed"), b"unique received bytes\x00")

    def test_remote_git_success_requires_a_portable_seal(self):
        unsealed = {"status": "ok", "result": {"turn": {}}, "artifacts": [], "shutdownConfirmed": True}
        projected = project_report(self.directory, {}, {}, self.directory, unsealed, original_commit="a" * 40)
        self.assertEqual(projected["status"], "failed")
        self.assertEqual(projected["terminationReason"], "workspace-error")
        self.assertEqual(projected["result"]["microTaskError"]["code"], "PORTABLE_SEAL_INVALID")
        self.assertEqual(unsealed["status"], "ok")

    def test_corrupt_bundle_leaves_the_board_object_store_unchanged(self):
        case = self.fixture_seal()
        before = self.object_set(case.source)
        (case.retained / "result.bundle").write_bytes(b"corrupt")
        with self.assertRaises(BoardError) as raised:
            self.verify(case)
        self.assertEqual(raised.exception.code, "PORTABLE_SEAL_INVALID")
        self.assertEqual(self.object_set(case.source), before)
        record = case.retained / "seal.json"
        seal = json.loads(record.read_bytes())
        seal["bundleSha256"] = sha256(b"corrupt").hexdigest()
        data = workspace._json(seal)
        record.write_bytes(data)
        case.reference["sha256"] = sha256(data).hexdigest()
        with self.assertRaises(BoardError) as invalid_git:
            self.verify(case)
        self.assertEqual(invalid_git.exception.code, "WORKSPACE_GIT_ERROR")
        self.assertEqual(self.object_set(case.source), before)

    def test_non_ancestor_leaves_the_board_object_store_unchanged(self):
        case = self.fixture_seal(unrelated=True)
        before = self.object_set(case.source)
        with self.assertRaises(BoardError) as raised:
            self.verify(case)
        self.assertEqual(raised.exception.details["returncode"], 1)
        self.assertEqual(self.object_set(case.source), before)

    def test_scope_violation_preserves_conflict_without_importing_objects(self):
        case = self.fixture_seal(outside=True)
        before = self.object_set(case.source)
        with self.assertRaises(BoardError) as raised:
            self.verify(case)
        self.assertEqual(raised.exception.code, "WORKSPACE_SCOPE_VIOLATION")
        self.assertEqual(raised.exception.details["paths"], ["outside"])
        self.assertEqual(self.object_set(case.source), before)
        conflict, = workspace.scope_conflicts(self.directory, case.manifest, *case.binding.values())
        self.assertEqual(conflict["blockingPaths"], ["outside"])

    def test_router_input_materializes_a_v7_manifest_whose_checkout_does_not_exist(self):
        source = self.repository("router-source")
        (source / "tracked.txt").write_bytes(b"router bytes\n")
        workspace._git(source, "add", "tracked.txt")
        workspace._git(source, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                       "commit", "-qm", "Router input")
        manifest = self.manifest(source)
        self.assertEqual(manifest["version"], 7)
        self.assertFalse(Path(manifest["checkoutRoot"]).exists())
        directory = self.workdir("router-mirror")
        frozen, expected = router_input.prepare(manifest, directory, state_dir=self.directory)
        self.assertEqual(read_bytes(frozen / "tracked.txt"), b"router bytes\n")
        self.assertTrue(router_input.verify(manifest, frozen, expected, state_dir=self.directory)["unchanged"])
        router_input.discard(frozen)
        self.assertFalse(frozen.exists())

    def test_portable_seal_recovery_replays_the_portable_diff_configuration(self):
        source = self.repository("recovery-source")
        contents = source / "allowed.txt"
        contents.write_bytes(b"one\ntwo\nthree\nfour\nfive\n")
        workspace._git(source, "add", "allowed.txt")
        workspace._git(source, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                       "commit", "-qm", "Recovery base")
        manifest = workspace.prepare(self.directory, "recovery", {
            "kind": "existing", "cwd": str(source), "access": "write", "writeScope": ["."],
            "base": {"kind": "working-tree"}, "integrator": {"role": "host"},
        })
        contents.write_bytes(b"one\nchanged\nthree\nfour\nfive\n")
        binding = ("task-recovery", "attempt-recovery")
        original = workspace.seal(self.directory, manifest, *binding, portable=True)
        patch = Path(original["diffPath"])
        original_bytes = read_bytes(patch)
        self.assertTrue(patch.with_name("pending.json").is_file())
        patch.with_name("output.json").unlink()
        patch.unlink()

        workspace._git(source, "config", "diff.context", "0")
        self.assertNotEqual(workspace._diff(source, original["inputCommit"], original["commit"]), original_bytes)
        recovered = workspace.seal(self.directory, manifest, *binding, portable=True)
        self.assertEqual(recovered["diffSha256"], original["diffSha256"])
        self.assertEqual(read_bytes(patch), original_bytes)
        self.assertEqual(workspace._line(source, "rev-parse", "--verify", original["ref"]), original["commit"])

    def test_materialize_worktree_failure_rolls_back_without_masking_the_error(self):
        source = self.repository("rollback-source")
        (source / "tracked.txt").write_bytes(b"rollback bytes\n")
        workspace._git(source, "add", "tracked.txt")
        workspace._git(source, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                       "commit", "-qm", "Rollback base")
        manifest = self.manifest(source)
        client = Mock()
        client.call.return_value = {"commits": [], "cacheId": None}
        node = self.workdir("rollback-node")
        bundle = self.directory / "rollback.bundle"
        metadata = _bundle(client, {"boardId": "board", "nodeId": "node"}, manifest, bundle,
                           {"projectLabel": source.name, "title": "Cleanup fixture"})
        key = SimpleNamespace(board_id="board", attempt_id="attempt-fixture")
        ledger = Ledger(node / "node.sqlite3", "node", 1)
        self.addCleanup(ledger.close)
        managed = ManagedWorkspaces(node, ledger, dict)
        transfer = self.directory / "rollback-input.tar"
        with tarfile.open(transfer, "w") as archive:
            archive.add(bundle, arcname="workspace.bundle")
        failure = BoardError("WORKSPACE_UNSUPPORTED", "Simulated checkout verification failure")
        with tarfile.open(transfer) as archive, \
             patch.object(workspace, "_checkout_observation", side_effect=failure):
            with self.assertRaises(BoardError) as raised:
                _materialize(managed, key, node, metadata, archive, archive.getmember("workspace.bundle"))
        self.assertIs(raised.exception, failure)
        self.assertTrue(raised.exception.details["preparationCleanup"]["removed"])
        row = ledger.managed_workspace(key.board_id, metadata["allocationId"])
        self.assertFalse(Path(row["work_dir"]).exists())

    def test_index_copy_uses_native_path_before_checking_existence(self):
        source = self.repository("native-index-source")
        (source / "file.txt").write_bytes(b"index bytes\n")
        workspace._git(source, "add", "file.txt")
        workspace._git(source, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                       "commit", "-qm", "Index base")
        index_path = Path(workspace._line(source, "rev-parse", "--path-format=absolute", "--git-path", "index"))
        seen = []
        original_native = workspace.native_path

        def record_native(path):
            seen.append(Path(path))
            return original_native(path)

        with patch.object(workspace, "native_path", side_effect=record_native), \
             workspace._index(source, state_dir=self.directory, copy=True) as env:
            self.assertTrue(Path(env["GIT_INDEX_FILE"]).is_file())
        self.assertGreaterEqual(seen.count(index_path), 2)

    def test_repository_path_uses_compact_cache_name_in_each_root(self):
        project_id = "a" * 64
        ledger = Ledger(self.directory / "node.sqlite3", "node", 1)
        self.addCleanup(ledger.close)
        config = {}
        managed = ManagedWorkspaces(self.directory, ledger, lambda: config)
        _, path = managed.cache_path(self.directory, "board", project_id)
        self.assertEqual(path, self.directory / "r" / project_id[:24])
        root = self.workdir("external-cache")
        managed.configure_root(config, str(root))
        container, path = managed.cache_path(self.directory, "board", project_id)
        self.assertEqual(container, root / "hmb")
        self.assertEqual(path.parent, container / "r")
        self.assertRegex(path.name, r"^[a-f0-9]{16}$")
        self.assertNotEqual(path, managed.cache_path(self.directory, "another-board", project_id)[1])
