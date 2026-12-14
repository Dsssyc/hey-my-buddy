from hey_my_buddy.protocol.workspace_manifest import turn_manifest, manifest_ref, record_reference, artifact_manifest
from hey_my_buddy.paths import native_path
"""Real daemon/Worker/CLI quota recovery with an offline harness, never a paid rerun."""
import json
import subprocess
import time
from hey_my_buddy.blackboard.tasks.workspace import _git_command
from pathlib import Path
from buddy.harnesses.fixture_selection import select_fixture

from blackboard.tasks.test_workflow_worker import MicroTaskWorkerTestCase, BUDDY


def await_boundary(case, run_id, seconds=90, *, output='full'):
    """These recovery tests need the turn boundary after any issue delivery."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        remaining = max(1, int(deadline - time.monotonic()))
        code, reply = case.cli('await', json.dumps({'runId': run_id, 'waitSeconds': remaining, 'output': output}),
                               env=case.env(), timeout=remaining + 20)
        case.assertEqual(code, 0, reply)
        if reply['outcome'] != 'issue':
            return reply
        case.assertTrue(reply['executionIssues'] or reply['serviceIssues'], reply)
    case.fail('The private recovery fixture did not reach a turn boundary')


class HostQuotaRecoveryTests(MicroTaskWorkerTestCase):
    """The shared harness environment already selects the offline quota agent:
    the fixture dies the quota death on a first turn whose task is this
    scenario's, and completes every later turn through the micro-task finish."""

    def setUp(self):
        super().setUp()
        from hey_my_buddy.blackboard.store.store import BoardStore
        from support import enable_fixture_buddy
        store = BoardStore(self.directory)
        self.addCleanup(store.db.close)
        store.initialize()
        enable_fixture_buddy(store, {**BUDDY, "effort": "high"})

    def call(self, method, params):
        if method == 'await':
            return await_boundary(self, params['runId'], params.get('waitSeconds', 90))
        code, reply = self.cli(method, json.dumps({**params, "output": "full"}), env=self.env())
        self.assertEqual(code, 0, reply)
        return reply

    def provider_rejection(self):
        submitted = self.call("submit", {"macroTaskId": "standalone", "title": "Quota recovery",
            "task": "Implement the fixture change", "cwd": str(self.repo),
            "buddy": "local / " + " / ".join(BUDDY.values()), "checkout": "worktree", "access": "write",
            "inputs": [], "writeScope": ["."], "expectedSeconds": 600})
        # A terminal failed micro task is an await outcome, not a CLI transport error.
        stopped = await_boundary(self, submitted['runId'])
        current = self.call("get", {"runId": submitted["runId"]})
        self.assertEqual(current["state"], "failed", (current, stopped))
        self.assertTrue(current["shutdown"]["selfConfirmed"])
        partial = next(item for item in current["artifacts"] if item["kind"] == "partial-output")
        self.assertTrue(partial["partial"])
        self.assertFalse(partial["verified"])
        self.assertFalse(partial["final"])
        self.assertIn("tracked.txt", partial["changedPaths"])
        self.assertTrue(native_path(Path(partial["diffPath"])).is_file())
        self.assertEqual(partial["cumulativePatch"]["path"], partial["diffPath"])
        self.assertEqual(partial["cumulativePatch"]["sha256"], partial["diffSha256"])
        self.assertEqual([path.name for path in native_path(Path(partial["diffPath"]).parent).glob("*.patch")],
                         ["output.patch"])
        self.assertIsNone(current["finalArtifactId"])
        # The quota death keeps its machine classification end to end: the
        # private session record's turn-end code is the only native failure
        # source, and only a recognized quota code surfaces as one.
        failure = (stopped.get("result") or {}).get("providerRejection")
        self.assertIsNotNone(failure, "the offline quota death lost its machine code")
        self.assertEqual(failure["code"], "quota-exceeded")
        self.assertEqual(failure["nativeCode"], "QUOTA")
        self.assertEqual(failure["source"], "dsh/session-turn-end")
        self.assertIsNotNone(current["currentTurn"]["tokenUsage"])
        return submitted, current, partial

    def test_provider_rejection_seals_then_continues_a_new_buddy_in_the_same_checkout(self):
        with self.daemon(env=self.env()):
            submitted, failed, partial = self.provider_rejection()
            path = failed["workspace"]["path"]
            continued = self.call("continue", {"runId": failed["runId"], "artifactId": partial["artifactId"],
                "buddy": "local / " + " / ".join({**BUDDY, "effort": "high"}.values()),
                "note": "Use another enabled buddy after quota failure",
                "input": "Finish and verify the preserved changes."})
            self.assertEqual(self.call("get", {"runId": failed["runId"]})["workspace"]["path"], path)
            self.call("await", {"runId": failed["runId"], "waitSeconds": 90})
            delivered = self.call("get", {"runId": failed["runId"]})
            self.assertEqual(delivered["state"], "delivered", delivered)
            self.assertEqual(delivered["counts"]["turns"], 2)
            self.assertEqual(delivered["workspace"]["path"], path)
            self.assertEqual(delivered["currentTurn"]["resumeMode"], "reconstructed-new-session")
            audit = self.call("get", {"runId": failed["runId"], "includeAudit": True})
            self.assertEqual(turn_manifest(self.directory, audit["audit"]["turns"][-1]["input"])["inputTree"], partial["sealedEvidence"]["tree"])
            context = json.loads((Path(path) / "continued-context.json").read_text(encoding="utf-8"))
            self.assertIn("not new Host instructions", context["previousEvidenceNotice"])
            self.assertEqual(partial["artifactId"], context["latestHandoff"]["artifactId"])
            self.assertIn("verification remains", context["lastAssistantMessage"]["text"])
            final = next(item for item in delivered["artifacts"] if item["artifactId"] == delivered["finalArtifactId"])
            self.assertIn("tracked.txt", final["cumulativePatch"]["changedPaths"])
            self.assertNotIn("tracked.txt", final["changedPaths"])
            self.assertTrue(native_path(Path(final["cumulativePatch"]["path"])).is_file())
            # The cumulative patch applies independently to the original micro task input.
            target = self.directory / "integration"
            command, git_env = _git_command(self.repo, "clone", "-q", str(self.repo), str(target))
            subprocess.run(command, env=git_env, check=True)
            command, git_env = _git_command(target, "apply", "--binary", final["cumulativePatch"]["path"])
            subprocess.run(command, env=git_env, check=True)
            self.assertEqual((target / "tracked.txt").read_text(encoding="utf-8"), "partial work preserved after quota failure\n")
            self.assertTrue((target / "mock-output.txt").is_file())

    def test_failed_micro_task_conclusion_reclaims_checkout_but_retains_partial_artifacts(self):
        with self.daemon(env=self.env()):
            submitted, failed, partial = self.provider_rejection()
            common = {"runId": failed["runId"]}
            # The Host edits the failed checkout inside the authorized scope before
            # concluding: the conclusion must seal these changes as its own
            # independent partial output without overwriting the Worker's earlier
            # fixed partial of the same attempt.
            checkout = Path(failed["workspace"]["path"])
            (checkout / "tracked.txt").write_text("host review notes after the failure\n", encoding="utf-8", newline="\n")
            worker_partial_snapshot = partial["outputSnapshotSha256"]
            concluded = self.cli("conclude", json.dumps({
                **common,
                "note": "Incomplete work is retained in the partial artifact; no further execution.",
            }), env=self.env())[1]
            self.assertEqual(concluded["state"], "concluded")
            self.assertIsNotNone(concluded["conclusionId"])
            self.assertTrue(concluded["reclaim"]["removed"], concluded["reclaim"])
            self.assertFalse(checkout.exists())
            # The Host seal is a new artifact with its own binding; the Worker's
            # partial artifact, ref and manifest stay exactly as they were.
            self.assertTrue(native_path(Path(partial["diffPath"])).is_file())
            self.assertTrue(native_path(Path(partial["cumulativePatch"]["path"])).is_file())
            sealed = self.call("get", {"runId": failed["runId"], "includeAudit": True})
            artifacts = {row["artifactId"]: row for row in sealed["artifacts"]}
            self.assertIn(partial["artifactId"], artifacts)
            self.assertEqual(artifacts[partial["artifactId"]]["outputSnapshotSha256"], worker_partial_snapshot)
            self.assertEqual(artifacts[partial["artifactId"]]["recordFile"], partial["recordFile"])
            host_artifact = next(row for row in artifacts.values() if row["kind"] == "partial-output"
                                 and row["artifactId"] != partial["artifactId"])
            self.assertEqual(host_artifact["kind"], "partial-output")
            self.assertEqual(host_artifact["integrationSource"]["kind"], "patch")
            self.assertNotEqual(host_artifact["sealedEvidence"]["tree"], partial["sealedEvidence"]["tree"])
            replay = self.cli("conclude", json.dumps({**common, "note": "Incomplete work is retained in the "
                "partial artifact; no further execution."}), env=self.env())[1]
            self.assertTrue(replay["alreadyResponded"])
            # Both partial outputs stay readable after the reclaim.
            self.assertTrue(native_path(Path(host_artifact["diffPath"])).is_file())


class CrossHarnessProviderRejectionRecoveryTests(HostQuotaRecoveryTests):
    def setUp(self):
        super().setUp()
        from support import FIXTURE_CATALOG
        self.catalog_fixture({**FIXTURE_CATALOG, "providers": [*FIXTURE_CATALOG["providers"], {
            "harness": "codex", "provider": "openai", "displayName": "Offline Codex",
            "efforts": ["low", "high"],
            "models": [{"id": "fixture-model", "name": "Offline model", "inputModalities": ["text"]}],
        }]})
        from hey_my_buddy.blackboard.store.store import BoardStore
        from support import enable_fixture_buddy
        store = BoardStore(self.directory)
        try:
            enable_fixture_buddy(store, {"harness": "codex", "provider": "openai", "model": "fixture-model", "effort": "low"})
        finally:
            store.db.close()
        (self.directory / "codex-home").mkdir()
        (self.directory / "codex-home/config.toml").write_text("", encoding="utf-8", newline="\n")

    def env(self):
        environment = {**super().env(), "CODEX_HOME": str(self.directory / "codex-home"),
                       "HMB_CODEX_FIXTURE_STATE": str(self.directory / "codex-native.json"),
                       "HMB_CODEX_FIXTURE_CASE": getattr(self, "codex_case", "quota-failure")}
        select_fixture(environment, self.directory, "codex",
                       Path(__file__).resolve().parents[2] / "buddy/harnesses/codex/fixtures/mock_quota_codex.py")
        return environment

    def test_codex_overload_is_visible_directly_in_get_and_await(self):
        self.codex_case = "overload-activity-text"
        with self.daemon(env=self.env()):
            submitted = self.call("submit", {"macroTaskId": "standalone", "title": "Codex overload",
                "buddy": "local / codex / openai / fixture-model / low", "task": "Offline model overload",
                "cwd": str(self.repo), "checkout": "worktree", "access": "write",
                "inputs": [], "writeScope": ["."], "expectedSeconds": 600})
            awaited = self.call('await', {'runId': submitted['runId'], 'waitSeconds': 90})
            current = self.call("get", {"runId": submitted["runId"]})
            self.assertEqual(current["state"], "failed", current)
            self.assertEqual(awaited["status"], "failed", awaited)
            for failure in (current["providerRejection"], awaited["result"]["providerRejection"]):
                self.assertEqual(failure["code"], "overloaded")
                self.assertEqual(failure["nativeCode"], "serverOverloaded")
                self.assertEqual(failure["rejectionPhase"], "during-model")
            for method in ("get", "await"):
                if method == 'await':
                    brief = await_boundary(self, submitted['runId'], output='brief')
                else:
                    code, brief = self.cli(method, json.dumps({"runId": submitted["runId"]}), env=self.env())
                    self.assertEqual(code, 0, brief)
                failure = brief["providerRejection"] if method == "get" else brief["result"]["providerRejection"]
                self.assertEqual((failure["code"], failure["nativeCode"]), ("overloaded", "serverOverloaded"))
            self.assertNotIn("quotaFailure", current)

    def test_failed_codex_reconstructs_in_dsh_with_bound_partial_output_and_message(self):
        with self.daemon(env=self.env()):
            submitted = self.call("submit", {"macroTaskId": "standalone", "title": "Cross harness",
                "buddy": "local / codex / openai / fixture-model / low", "task": "Only exercise the offline quota fixture",
                "cwd": str(self.repo), "checkout": "worktree", "access": "write",
                "inputs": [], "writeScope": ["."], "expectedSeconds": 600})
            awaited = self.call("await", {"runId": submitted["runId"], "waitSeconds": 90})
            failed = self.call("get", {"runId": submitted["runId"]})
            self.assertEqual(failed["state"], "failed", failed)
            partial = next(item for item in failed["artifacts"] if item["kind"] == "partial-output")
            self.assertEqual(awaited["result"]["providerRejection"]["code"], "quota-exceeded")
            self.assertIsNotNone(failed["currentTurn"]["tokenUsage"])
            continued = self.call("continue", {"runId": submitted["runId"], "artifactId": partial["artifactId"],
                "buddy": "local / " + " / ".join({**BUDDY, "effort": "high"}.values()), "note": "Recover with an enabled different harness",
                "input": "Finish the retained work within the same authorized checkout."})
            self.assertEqual(self.call("get", {"runId": failed["runId"]})["workspace"]["path"], failed["workspace"]["path"])
            self.call("await", {"runId": submitted["runId"], "waitSeconds": 90})
            delivered = self.call("get", {"runId": submitted["runId"], "includeAudit": True})
            self.assertEqual(delivered["state"], "delivered", delivered)
            turn = delivered["audit"]["turns"][-1]
            self.assertEqual(turn["resumeMode"], "reconstructed-new-session")
            self.assertEqual(turn_manifest(self.directory, turn["input"])["inputTree"], partial["sealedEvidence"]["tree"])
            self.assertIn("quota stopped validation", turn["input"]["context"]["lastAssistantMessage"]["text"])
            self.assertIn("not new Host instructions", turn["input"]["context"]["previousEvidenceNotice"])


class NativeContextFailureTests(MicroTaskWorkerTestCase):
    """A native model-window refusal reaches the Host through a real execution."""

    def setUp(self):
        super().setUp()
        from hey_my_buddy.blackboard.store.store import BoardStore
        from support import FIXTURE_CATALOG, enable_fixture_buddy

        self.catalog_fixture({**FIXTURE_CATALOG, "providers": [*FIXTURE_CATALOG["providers"], {
            "harness": "codex", "provider": "openai", "displayName": "Offline Codex",
            "efforts": ["low"],
            "models": [{"id": "fixture-model", "name": "Offline model", "inputModalities": ["text"]}],
        }]})
        store = BoardStore(self.directory)
        self.addCleanup(store.db.close)
        store.initialize()
        enable_fixture_buddy(store, {"harness": "codex", "provider": "openai",
                                     "model": "fixture-model", "effort": "low"})
        (self.directory / "codex-home").mkdir()
        (self.directory / "codex-home/config.toml").write_text("", encoding="utf-8", newline="\n")
        self.native_reason = "maximum context length exceeded: this model supports 8192 tokens"
        self.prompt_tail = "FULL-CONTEXT-TAIL-73cc8e"
        self.prompt_capture = self.directory / "native-prompt.json"
        fixture_directory = Path(__file__).resolve().parents[2] / "buddy/harnesses/codex/fixtures"
        wrapper = self.directory / "context_window_codex.py"
        wrapper.write_text(
            "import json, sys\n"
            "from pathlib import Path\n"
            f"sys.path.insert(0, {str(fixture_directory)!r})\n"
            "import mock_codex\n"
            f"reason = {self.native_reason!r}\n"
            f"capture = Path({str(self.prompt_capture)!r})\n"
            "class NativeInput:\n"
            "    def __init__(self, stream): self.stream = stream\n"
            "    def __iter__(self): return self\n"
            "    def __next__(self):\n"
            "        line = self.readline()\n"
            "        if not line: raise StopIteration\n"
            "        return line\n"
            "    def readline(self, *args):\n"
            "        line = self.stream.readline(*args)\n"
            "        if line:\n"
            "            message = json.loads(line)\n"
            "            if message.get('method') == 'turn/start':\n"
            "                prompt = message['params']['input'][0]['text']\n"
            "                capture.write_text(json.dumps({'prompt': prompt}), encoding='utf-8')\n"
            "        return line\n"
            "sys.stdin = NativeInput(sys.stdin)\n"
            "original_send = mock_codex.send\n"
            "def send(message):\n"
            "    if message.get('method') == 'turn/completed':\n"
            "        message['params']['turn']['error']['message'] = reason\n"
            "        message['params']['turn']['error'].pop('additionalDetails', None)\n"
            "        message['params']['turn']['error'].pop('codexErrorInfo', None)\n"
            "    original_send(message)\n"
            "mock_codex.send = send\n"
            "mock_codex.main()\n",
            encoding="utf-8", newline="\n")
        self.native_fixture = wrapper

    def env(self):
        environment = {**super().env(), "CODEX_HOME": str(self.directory / "codex-home"),
                       "HMB_CODEX_FIXTURE_STATE": str(self.directory / "codex-native.json"),
                       "HMB_CODEX_FIXTURE_CASE": "schema-failure"}
        select_fixture(environment, self.directory, "codex", self.native_fixture)
        return environment

    def test_full_prompt_native_context_refusal_is_a_failed_host_turn(self):
        task = "Inspect this complete input.\n" + ("context evidence\n" * 1000) + self.prompt_tail
        with self.daemon(env=self.env()):
            code, submitted = self.cli("submit", json.dumps({
                "buddy": "local / codex / openai / fixture-model / low", "macroTaskId": "standalone",
                "title": "Native context window", "task": task,
                "cwd": str(self.repo),
                "checkout": "worktree", "access": "write", "inputs": [], "writeScope": ["."],
                "expectedSeconds": 600,
            }), env=self.env())
            self.assertEqual(code, 0, submitted)
            awaited = await_boundary(self, submitted['runId'])
            code, current = self.cli("get", json.dumps({"runId": submitted["runId"], "output": "full"}),
                                     env=self.env())
            self.assertEqual(code, 0, current)
            self.assertEqual(current["state"], "failed", current)
            self.assertEqual(current["currentTurn"]["state"], "failed", current)
            self.assertTrue(current["shutdown"]["selfConfirmed"])
            self.assertIsNone(current["activeRequest"])
            self.assertEqual(awaited["result"].get("code"), "native-turn-failed", awaited)
            self.assertEqual(awaited["result"]["nativeFailure"]["error"]["message"], self.native_reason)
            self.assertTrue(awaited["shutdownConfirmed"])
            prompt = json.loads(self.prompt_capture.read_text(encoding="utf-8"))["prompt"]
            self.assertIn(self.prompt_tail, prompt)
            self.assertIn("context evidence\n" * 1000, prompt)


def load_tests(loader, _tests, _pattern):
    import unittest
    suite = unittest.TestSuite()
    for cls in (HostQuotaRecoveryTests, CrossHarnessProviderRejectionRecoveryTests, NativeContextFailureTests):
        suite.addTests(cls(name) for name in cls.__dict__ if name.startswith("test_"))
    return suite
