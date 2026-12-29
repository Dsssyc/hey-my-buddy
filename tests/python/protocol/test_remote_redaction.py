import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from hey_my_buddy.protocol.node_control import remote_discovery_view
from hey_my_buddy.protocol.remote_redaction import (
    RemotePathRedactor, redact_remote_reason, redact_remote_report,
)


class RemoteRedactionTests(unittest.TestCase):
    def test_longest_root_and_exact_path_boundary(self):
        node = "/tmp/node-private"
        state = node + "/boards/fixture"
        redactor = RemotePathRedactor(node_root=node, state_dir=state,
                                      checkout_root=state + "/w", bare_cache=state + "/repo",
                                      workspace_root=node + "/public")
        self.assertEqual(redactor.redact_value([
            state + "/w/src/foo.py", state + "/repo/HEAD", state + "/receipts",
            node, node + "_sibling", "/other" + node, "<remote-workspace-root>/src/foo.py", "src/foo.py",
        ]), [
            "./src/foo.py", "<remote-repo>/HEAD", "<remote-state>/receipts",
            "<remote-node>", node + "_sibling", "/other" + node, "<remote-workspace-root>/src/foo.py", "src/foo.py",
        ])

    def test_windows_path_variants(self):
        root = r"D:\Fixture Node\Private"
        redactor = RemotePathRedactor(node_root=root, checkout_root=r"D:\hmb-probe")
        for path in (root, r"d:\fixture node\PRIVATE", "D:/Fixture Node/Private",
                     "\\\\?\\" + root, json.dumps(root)[1:-1],
                     json.dumps("\\\\?\\" + root)[1:-1]):
            with self.subTest(path=path):
                self.assertEqual(redactor.redact_text(f'operation: "{path}"'), 'operation: "<remote-node>"')
        self.assertEqual(redactor.redact_text(root + "_other"), root + "_other")
        self.assertEqual(redactor.redact_text(r"D:\hmb-probe"), ".")

    def test_windows_drive_root_consumes_its_slash_only_at_the_root(self):
        redactor = RemotePathRedactor(checkout_root="D:\\")
        for root in ("D:\\", "d:/", "D:\\\\"):
            with self.subTest(root=root):
                self.assertEqual(redactor.redact_text(f'"{root}"'), '"."')
                slash = root[2:]
                self.assertEqual(redactor.redact_text(root + "sub"), "." + slash + "sub")

    def test_resolved_root_and_incremental_discovery(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            real = root / "native"
            runner = root / "runner" / ".." / "native"
            redactor = RemotePathRedactor()
            self.assertEqual(redactor.redact_text(str(real)), str(real))
            redactor.add_discovery({"command": ["launcher", str(runner), "src/foo.py"]})
            self.assertEqual(redactor.redact_text(str(runner)), "<remote-harness>")
            self.assertEqual(redactor.redact_text(str(real)), "<remote-harness>")
            self.assertEqual(redactor.redact_text("launcher src/foo.py"), "launcher src/foo.py")

    def test_nested_reason_removes_remote_cwd(self):
        node = "/tmp/private-node"
        host = r"D:\hmb-probe"
        redactor = RemotePathRedactor(node_root=node, checkout_root=host)
        failure = {"code": "harness.working-directory-rejected", "params": {
            "cwd": node + "/worktree", "systemReason": "Rejected: " + node}}
        reason = {"code": "dispatch.buddy-rejected", "params": {"cause": failure}}
        clean = redact_remote_reason(reason, redactor=redactor)["params"]["cause"]
        self.assertEqual(clean, {"code": "harness.remote-working-directory-rejected",
                                 "params": {"systemReason": "Rejected: <remote-node>"}})
        failure["params"] = {"cwd": host, "systemReason": f"Rejected: {host}"}
        self.assertEqual(redact_remote_reason(reason, redactor=redactor)["params"]["cause"],
                         {"code": "harness.remote-working-directory-rejected",
                          "params": {"systemReason": "Rejected: ."}})

    def test_discovery_projects_all_diagnostic_surfaces(self):
        binary = "/private/harness/bin"
        rejected = {"code": "harness.working-directory-rejected", "params": {
            "cwd": "/private/harness", "systemReason": "Rejected"}}
        record = {
            "harness": "dsh", "version": "0.3.0", "executable": binary, "command": [binary], "reason": rejected,
            "lastProbe": {"reason": rejected}, "candidates": [{"path": binary, "reason": rejected}],
            "accountReadFailure": {"reason": {"code": "test", "params": {"binary": binary}}, "message": binary,
                                   "errorType": "OSError", "diagnosticCode": "unavailable", "observedAt": "yesterday",
                                   "status": "failed", "extra": binary},
        }
        projected = remote_discovery_view(record)
        self.assertEqual(projected["version"], "0.3.0")
        self.assertEqual(set(projected["accountReadFailure"]),
                         {"reason", "errorType", "diagnosticCode", "observedAt", "status"})
        for diag in (projected, projected["lastProbe"], projected["candidates"][0]):
            self.assertEqual(diag["reason"]["code"], "harness.remote-working-directory-rejected")
        self.assertNotIn("/private/harness", json.dumps(projected))

    def test_report_projects_seals_and_keeps_message_hashes_consistent(self):
        root = "/tmp/remote-fixture"
        text = "Worked in " + root
        message = {"text": text, "sourceBytes": len(text), "sha256": hashlib.sha256(text.encode()).hexdigest(),
                   "truncated": False}
        report = {"error": text, "result": {
            "turnResultPath": root + "/turn-output.json", "harnessAttempts": [
                {"retry": False, "harness": {"version": "1.2.3", "executable": root + "/bin"}}],
            "turn": {"outcome": {"summary": text}, "provenance": {"note": text}},
            "nativeCheckpoint": {"lastAssistantMessage": message},
            "lastAssistantMessage": message,
            "partialSealError": {"code": "OUTSIDE", "message": text, "details": {
                "argv": [root], "stderr": text, "changedPaths": ["src/foo.py", root + "/bad"]}},
            "sessionRecordFailure": {"code": "session-record-write-failed", "params": {
                "category": "OSError", "message": text, "closeFailure": {"category": "OSError", "message": text}}},
        }}
        view = redact_remote_report(report, redactor=RemotePathRedactor(node_root=root))
        self.assertNotIn(root, json.dumps(view))
        self.assertEqual(view["result"]["harnessAttempts"][0]["harness"]["version"], "1.2.3")
        self.assertEqual(view["result"]["partialSealError"]["details"], {"changedPaths": ["src/foo.py"]})
        for result in (view["result"], view["result"]["nativeCheckpoint"]):
            actual = result["lastAssistantMessage"]
            raw = actual["text"].encode()
            self.assertEqual((actual["sourceBytes"], actual["sha256"]), (len(raw), hashlib.sha256(raw).hexdigest()))
        self.assertIn(root, report["result"]["lastAssistantMessage"]["text"])


if __name__ == "__main__":
    unittest.main()
