"""The CLI separates stop requests from terminal cancellation on a private service."""
import json
from pathlib import Path

from blackboard.tasks.test_workflow_worker import FIXTURE, MicroTaskWorkerTestCase
from fake_executable import make_fake_executable
from support import wait_for


class InterruptCancelServiceTests(MicroTaskWorkerTestCase):
    def held_prompt(self):
        started = self.directory / "prompt-started"
        release = self.directory / "release-prompt"
        # Hold the offline model's prompt until the real service requests interruption.
        # The harness then uses its usual finish and process shutdown paths.
        source = (
            "import importlib.util, sys, time\n"
            "from pathlib import Path\n"
            f"spec = importlib.util.spec_from_file_location('interrupt_agent', {str(FIXTURE)!r})\n"
            "module = importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(module)\n"
            "original = module.WorkflowAgent.run_micro_task_prompt\n"
            "def held_prompt(self, message):\n"
            f"    Path({str(started)!r}).write_text('running')\n"
            f"    while not Path({str(release)!r}).exists():\n"
            "        time.sleep(0.02)\n"
            "    return original(self, message)\n"
            "module.WorkflowAgent.run_micro_task_prompt = held_prompt\n"
            f"sys.argv[1:1] = ['--fixture-root', {str(self.directory)!r}]\n"
            "module.main()\n"
        )
        self.harness_cli = make_fake_executable(self.directory / "interrupt-bin", "dsh", source=source)
        return started, release

    def test_real_cli_requires_stop_then_cancels(self):
        started, release = self.held_prompt()
        with self.daemon(env=self.env()):
            code, submitted = self.submit("interrupt-then-cancel", checkout="worktree")
            self.assertEqual(code, 0, submitted)
            self.assertTrue(wait_for(started.exists, timeout=30))
            selector = {"runId": submitted["runId"]}
            packet = {**selector, "note": "Close after confirmed stop"}
            try:
                code, refused = self.cli("cancel", json.dumps(packet), env=self.env())
                self.assertEqual(code, 1, refused)
                self.assertEqual(refused["error"]["code"], "SHUTDOWN_UNCONFIRMED")

                code, stop = self.cli("interrupt", json.dumps(selector), env=self.env())
                self.assertEqual(code, 0, stop)
                self.assertTrue(stop["stopEventId"])
                self.assertIsNone(self.cli("get", json.dumps(selector), env=self.env())[1]["cancellation"])
            finally:
                release.write_text("finish")
            code, stopped = self.cli("await", json.dumps({**selector, "waitSeconds": 60}), env=self.env())
            self.assertEqual(code, 0, stopped)
            self.assertTrue(stopped["shutdownConfirmed"])
            view = self.cli("get", json.dumps(selector), env=self.env())[1]
            if view["state"] == "delivered":
                packet["artifactId"] = view["finalArtifactId"]
            code, cancelled = self.cli("cancel", json.dumps(packet), env=self.env())
            self.assertEqual(code, 0, cancelled)
            self.assertEqual(cancelled["state"], "cancelled")
            self.assertTrue(cancelled["reclaim"]["removed"], cancelled)
            self.assertFalse(Path(cancelled["reclaim"]["path"]).exists())


def load_tests(loader, _tests, _pattern):
    return loader.loadTestsFromTestCase(InterruptCancelServiceTests)
