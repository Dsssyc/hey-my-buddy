"""Production portable dispatch and archive import over two real C4 relays."""
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import struct
import subprocess
import sys
import tarfile

import psutil

from fake_executable import make_fake_executable
from protocol.test_c4_relay import bridge, test_binary, until
from support import BoardTestCase

from hey_my_buddy import workspace
from buddy.node.fixture_daemon import configure_peer
from hey_my_buddy.paths import native_path
from hey_my_buddy.private_dirs import remove_tree
from hey_my_buddy.protocol.c4_relay import read_private_json
from hey_my_buddy.protocol.transport import call_service
from hey_my_buddy.protocol.node_client import NodeClient, NodeEndpoint, NodeTarget, attempt_directory, dispatch_input_path


class PortableWorkspaceTests(BoardTestCase):
    def call(self, operation, **params):
        return call_service(operation, params, state_dir=self.directory)

    def view(self, run):
        return self.call("get", runId=run)

    def row(self, run):
        with closing(sqlite3.connect(self.directory / "board.sqlite3")) as db:
            db.row_factory = sqlite3.Row
            row = db.execute("SELECT a.*,d.dispatch_state FROM attempts a JOIN attempt_dispatches d USING(attempt_id)"
                             " WHERE a.task_id=? ORDER BY a.generation DESC LIMIT 1", (run,)).fetchone()
            return dict(row) if row else {}

    def delivery(self, run, *, generation=1):
        def result():
            row = self.row(run)
            if row.get("generation") == generation and row["shutdown_confirmed"]:
                return self.view(run)
            return None

        try:
            view = until(result, timeout=40)
            self.assertEqual(view["state"], "delivered")
            return view
        except AssertionError as failure:
            issue = self.row(run)
            logs = {}
            for path in (self.directory / "test-daemon.log", self.directory / "portable-node.log"):
                logs[path.name] = path.read_text(errors="replace")[-3000:]
            with closing(sqlite3.connect(self.directory / "board.sqlite3")) as db:
                db.row_factory = sqlite3.Row
                issues = [dict(item) for item in db.execute("SELECT * FROM execution_issues")]
            raise AssertionError((failure, issue, issues, logs)) from failure

    def repository(self):
        root = self.workdir("portable-source")
        workspace._git(root, "init", "-q")
        # Windows core.autocrlf must never corrupt the asserted bytes.
        (root / ".gitignore").write_bytes(b"*.log\n")
        (root / ".gitattributes").write_bytes(b"*.txt text eol=lf\n")
        (root / "tracked.txt").write_bytes(b"base\n")
        (root / "binary.dat").write_bytes(b"\x00\xff")
        (root / "文字").write_bytes("unicode\n".encode())
        (root / "script").write_bytes(b"#!/bin/sh\n")
        workspace._git(root, "add", ".")
        workspace._git(root, "update-index", "--chmod=+x", "script")
        if os.name != "nt":
            (root / "script").chmod(0o755)
        workspace._git(root, "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test", "commit", "-qm", "Base")
        base = workspace._line(root, "rev-parse", "HEAD")
        (root / "tracked.txt").write_bytes(b"staged\n")
        workspace._git(root, "add", "tracked.txt")
        (root / "tracked.txt").write_bytes(b"unstaged\n")
        (root / "selected.txt").write_bytes(b"selected\n")
        (root / "ignored.log").write_bytes(b"not copied\n")
        return root, base

    def test_two_git_turns_and_remote_folder_over_c4(self):
        binary = test_binary(self)
        codex = Path(__file__).parents[2] / "buddy" / "harnesses" / "codex" / "fixtures" / "mock_codex.py"
        fixture_env = {"HMB_CODEX_FIXTURE_CASE": "portable-workspace",
                       "HMB_CODEX_FIXTURE_STATE": str(self.directory / "portable-codex.json"),
                       "HMB_PORTABLE_STARTED": str(self.directory / "portable-started"),
                       "HMB_PORTABLE_TURN_TWO": str(self.directory / "portable-turn-two"),
                       "HMB_PORTABLE_RELEASE": str(self.directory / "portable-release")}
        command = ("import os, runpy, sys\n"
                   f"os.environ.update({fixture_env!r})\n"
                   f"sys.path.insert(0, {str(codex.parent)!r})\n"
                   f"runpy.run_path({str(codex)!r}, run_name='__main__')\n")
        executable = str(make_fake_executable(self.directory / "portable-bin", "codex", source=command))
        options = {"HMB_CODEX_CLI": executable}
        with bridge(self.directory, binary) as mesh, self.daemon(env=options):
            node = None
            network = self.call("mesh-configure", action="add", network=mesh)
            remote = self.directory / "portable-node"
            init = configure_peer({"stateDir": str(remote), "nodeName": "portable", "boardId": network["boardId"],
                              "network": mesh | {"relayId": "portable", "seeds": [network["bridges"][0]["seedUrl"]]}})
            with (self.directory / "portable-node.log").open("wb") as log:
                child = subprocess.Popen([sys.executable, "-m", "buddy.node.fixture_daemon",
                                          str(remote), "--remote"], stdin=subprocess.DEVNULL,
                                         stdout=log, stderr=subprocess.STDOUT, env=self.child_environment(options | {"PATH": str(Path(executable).parent) + os.pathsep + os.environ["PATH"]}))
            try:
                until(lambda: read_private_json(remote / "network" / "relay.json"))
                self.assertEqual(until(lambda: self.call("node-pair", **init))["trustState"], "active")
                node = init["nodeId"]
                health = next(row for row in self.call("capabilities", nodeId=node, harness="codex", refresh=True)["harnesses"]
                              if row["harness"] == "codex")
                self.assertEqual(health["status"], "ready", health)
                def remote_endpoint():
                    relay = read_private_json(remote / "network" / "relay.json")
                    return NodeEndpoint(node, relay["url"], relay["ipcRoot"], init["relayRoute"])
                remote_client = NodeClient(network["boardId"], {
                    node: NodeTarget(init["token"], remote_endpoint)})
                try:
                    snapshot = remote_client.get_catalog_snapshot(
                        {"boardId": network["boardId"], "nodeId": node})
                    changes = [{"harness": item["harness"], "provider": item["provider"],
                                "model": item["model"], "effort": item["effort"], "enabled": True}
                               for item in snapshot["buddies"] if item["harness"] == "codex"]
                    self.assertTrue(changes)
                    remote_client.set_local_buddy_enabled({
                        "boardId": network["boardId"], "nodeId": node, "changes": changes})
                finally:
                    remote_client.close()
                def mirrored_enabled():
                    with closing(sqlite3.connect(self.directory / "board.sqlite3")) as db:
                        return db.execute(
                            "SELECT COUNT(*) FROM buddies WHERE node_id=? AND harness='codex' AND enabled=1",
                            (node,)).fetchone()[0] > 0
                until(mirrored_enabled)
                buddy = "portable / codex / openai / fixture-model / low"
                source, _base = self.repository()
                run = self.call("submit", cwd=str(source), title="Portable Git", task="PORTABLE_TURN_ONE",
                                macroTaskId="standalone", checkout="worktree", access="write", writeScope=["."],
                                inputs=["selected.txt"], expectedSeconds=30, executionTarget=node, buddy=buddy)["runId"]
                first = self.delivery(run)
                first_attempt = self.row(run)
                first_artifact = next(artifact for artifact in first["artifacts"] if artifact["artifactId"] == first["finalArtifactId"])
                self.assertEqual(first_artifact["kind"], "output")
                self.assertFalse(any(self.directory.glob("workspaces/ws-*/checkout")))
                self.call("continue", runId=run, artifactId=first["finalArtifactId"], input="PORTABLE_TURN_TWO")
                until((self.directory / "portable-turn-two").exists, timeout=40)
                second_attempt = self.row(run)
                binding = {"boardId": network["boardId"], "nodeId": node, "taskId": run,
                           "attemptId": second_attempt["attempt_id"], "generation": 2}
                with tarfile.open(dispatch_input_path(self.directory / "dispatch-inputs", binding, portable=True)) as archive:
                    packed = json.load(archive.extractfile("execution-input.json"))
                    self.assertEqual(set(archive.getnames()), {"execution-input.json", "workspace.bundle"})
                    bundle = archive.extractfile("workspace.bundle").read()
                    self.assertEqual(sha256(bundle).hexdigest(), packed["workspaceBundle"]["sha256"])
                    _, pack = bundle.split(b"\n\n", 1)
                    self.assertEqual(struct.unpack(">4sII", pack[:12]), (b"PACK", 2, 0))
                    self.assertNotIn("credentialFile", packed)
                    self.assertNotIn("stateDir", packed)
                    self.assertNotIn("sessionRecordPath", packed)
                    self.assertTrue(packed["claim"]["turn"]["priorSessions"])
                    self.assertNotIn("recordPath", packed["claim"]["turn"]["priorSessions"][0])
                (self.directory / "portable-release").touch()
                second = self.delivery(run, generation=2)
                with closing(sqlite3.connect(self.directory / "board.sqlite3")) as db:
                    output = db.execute("SELECT output_commit FROM workflow_artifacts WHERE artifact_id=?",
                                        (second["finalArtifactId"],)).fetchone()[0]
                    first_commit = db.execute("SELECT output_commit FROM workflow_artifacts WHERE artifact_id=?",
                                              (first["finalArtifactId"],)).fetchone()[0]
                    initial, staged = db.execute("SELECT input_commit,staged_commit FROM workflow_artifacts"
                                                 " WHERE run_id=? AND kind='input'", (run,)).fetchone()
                    self.assertEqual(db.execute("SELECT COUNT(*) FROM agent_credentials WHERE attempt_id=?",
                                                (first_attempt["attempt_id"],)).fetchone()[0], 0)
                self.assertEqual(workspace._git(source, "show", output + ":output.txt"), b"turn two\n")
                self.assertEqual(workspace._line(source, "rev-parse", output + "^"), first_commit)
                self.assertEqual(workspace._git(source, "show", staged + ":tracked.txt"), b"staged\n")
                self.assertEqual(workspace._git(source, "show", initial + ":tracked.txt"), b"unstaged\n")
                self.assertIn("100755 blob", workspace._line(source, "ls-tree", output, "script"))
                self.assertEqual(workspace._git(source, "show", output + ":文字"), b"unicode\n")
                folder = self.workdir("node-folder")
                (folder / "folder-input").write_text("folder evidence")
                folder_run = self.call("submit", cwd=str(folder), title="Portable folder", task="PORTABLE_FOLDER",
                                       macroTaskId="standalone", checkout="none", access="read", expectedSeconds=30,
                                       executionTarget=node, buddy=buddy)["runId"]
                self.delivery(folder_run)
                # Archive acknowledgement removes the transferred attempt copy at the node.
                evidence = remote / "boards" / network["boardId"] / "attempts"
                for delivered in (run, folder_run):
                    with self.subTest(run=delivered):
                        until(lambda: not native_path(evidence / delivered).exists())
                missing = self.call("submit", cwd=str(folder / "absent"), title="Missing remote folder",
                                    task="PORTABLE_FOLDER", macroTaskId="standalone", checkout="none", access="read",
                                    expectedSeconds=30, executionTarget=node, buddy=buddy)["runId"]
                until(lambda: self.row(missing).get("shutdown_confirmed"))
                self.assertEqual(self.view(missing)["state"], "failed")
                self.assertEqual(json.loads(self.row(missing)["result_json"])["result"]["code"],
                                 "WORKSPACE_UNAVAILABLE")
                interrupted = self.call(
                    "submit", cwd=str(source), title="Interrupted remote Git", task="PORTABLE_HOLD",
                    macroTaskId="standalone", checkout="worktree", access="write", writeScope=["."],
                    inputs=["selected.txt"], expectedSeconds=30, executionTarget=node, buddy=buddy)["runId"]
                until((self.directory / "portable-started").exists)
                attempt = self.row(interrupted)
                binding = binding | {"taskId": interrupted, "attemptId": attempt["attempt_id"], "generation": 1}
                marker = read_private_json(attempt_directory(remote, binding) / "spawn.marker")
                self.assertEqual(marker["attempt"], binding)
                psutil.Process(marker["processIdentity"]["pid"]).kill()
                until(lambda: self.row(interrupted).get("shutdown_confirmed"))
                report = json.loads(self.row(interrupted)["result_json"])
                self.assertEqual(report["terminationReason"], "interrupted")
                self.assertIn("partialWorkspaceSeal", report["result"])
                partial = next(item["artifactId"] for item in self.view(interrupted)["artifacts"]
                               if item["kind"] == "partial-output")
                scoped = self.call(
                    "submit", cwd=str(source), title="Scope conflict", task="Write outside scope in the fixture",
                    macroTaskId="standalone", checkout="worktree", access="write", writeScope=["selected.txt"],
                    inputs=["selected.txt"], expectedSeconds=30, executionTarget=node, buddy=buddy)["runId"]
                until(lambda: self.row(scoped).get("shutdown_confirmed"))
                conflict = self.view(scoped)
                self.assertEqual(conflict["workspaceConflicts"][0]["blockingPaths"], ["output.txt"])
                (remote / "close-fixture").touch()
                self.assertEqual(child.wait(timeout=15), 0)
                remove_tree(remote)
                self.assertFalse(native_path(remote).exists())
                resolved = self.call("continue", runId=scoped, requestId=conflict["activeRequest"]["requestId"],
                                     resolution="restore",
                                     observedFingerprint=conflict["workspaceConflicts"][0]["observedFingerprint"])
                self.assertEqual(resolved["resolutionState"], "restored")
                self.call("continue", runId=interrupted, artifactId=partial, input="Resume when the node returns")
                self.call("interrupt", runId=interrupted, note="End without a second execution")
                until(lambda: self.row(interrupted).get("shutdown_confirmed")
                      and self.view(interrupted)["state"] == "interrupted", timeout=70)
                closed = self.call("cancel", runId=interrupted, note="Reviewed partial output offline")
                self.assertEqual(closed["state"], "cancelled")
                # Create an independent Host edit and integrate both Git histories
                # offline before asking the Board to verify the three-way result.
                target = self.directory / "integration-target"
                workspace._git(source, "worktree", "add", "--detach", str(target), initial)
                git_identity = ("-c", "user.name=Fixture", "-c", "user.email=fixture@example.test")
                (target / "host.txt").write_text(" independent Host edit\n")
                workspace._git(target, "add", "host.txt")
                workspace._git(target, *git_identity, "commit", "-qm", "Host edit")
                before = workspace._line(target, "rev-parse", "HEAD")
                workspace._git(target, *git_identity, "merge", "--no-ff", "--no-edit", output)
                accepted = self.call("accept", runId=run, artifactId=second["finalArtifactId"], note="Inspected both turns",
                                     target={"path": str(target), "ref": "HEAD"}, beforeCommit=before)
                self.assertEqual((target / "host.txt").read_text(), " independent Host edit\n")
                self.assertEqual(accepted["state"], "accepted")
                self.assertEqual(self.view(run)["integrations"][0]["state"], "verified")
            finally:
                # A failure must never leave the remote node, its execution or
                # the Windows c4 relay behind.
                if child.poll() is None:
                    (self.directory / "portable-release").touch()
                    (remote / "close-fixture").touch()
                    try:
                        child.wait(timeout=10)
                    except subprocess.TimeoutExpired:
                        pass
                if child.poll() is None:
                    try:
                        for member in psutil.Process(child.pid).children(recursive=True):
                            member.kill()
                    except psutil.NoSuchProcess:
                        pass
                    child.kill()
                child.wait(timeout=15)
