"""A replacement private service reconnects executions using durable identity."""
from __future__ import annotations
from types import SimpleNamespace
from hey_my_buddy.paths import native_path

import json
import os
import signal
import subprocess
import sys
import time
import psutil
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

from fake_executable import make_fake_executable
from support import FIXTURE_CATALOG, BoardTestCase, seed_buddy, wait_for
from blackboard.routing.fixtures.router_tool_receipt import claim_tool_receipt
from blackboard.routing.test_router_dispatch import RouterDispatchTestCase
from blackboard.tasks.test_workflow import WorkflowTestCase
from hey_my_buddy.blackboard.routing import router
from hey_my_buddy.blackboard.store.store import BoardStore
from hey_my_buddy.protocol.client import BoardClient
from hey_my_buddy.protocol.execution import fsync_json
from hey_my_buddy.protocol.process_identity import inspect_process_identity, kill_verified_process_session
from hey_my_buddy.protocol.process_start import process_start
from hey_my_buddy.protocol.run_identity import RunIdentity
from hey_my_buddy.protocol.transport import _read_endpoint, _request
from support import NodeEvidence
from hey_my_buddy.protocol.node_client import attempt_directory
from hey_my_buddy.private_dirs import attempt_root


class PrivateExecutionRecoveryTests(BoardTestCase):
    """Only explicit command children run; each case owns its daemon and state."""

    def freeze_execution(self, identity):
        self.assertEqual(process_start(identity["pid"], include_exited=False), identity["startedAt"])
        if os.name == "nt":
            from hey_my_buddy.protocol.windows_process import WindowsAPI

            api = WindowsAPI()
            job = api.open_job(identity["jobName"])
            self.assertIsNotNone(job, identity)
            frozen = {}
            try:
                # A venv root can be a launcher waiting for another Python.
                # Freeze every member, including any created during this pass.
                while True:
                    pending = [member for member in api.process_identities(job)
                               if (member["pid"], member["startedAt"]) not in frozen]
                    if not pending:
                        return list(frozen.values())
                    for member in pending:
                        process = psutil.Process(member["pid"])
                        self.assertEqual(process_start(member["pid"], include_exited=False), member["startedAt"])
                        process.suspend()
                        frozen[member["pid"], member["startedAt"]] = (member, process)
            finally:
                api.close(job)
        os.kill(identity["pid"], signal.SIGSTOP)
        return None

    def resume_execution(self, identity, process):
        if os.name == "nt":
            for member, frozen in reversed(process or []):
                if process_start(member["pid"], include_exited=False) == member["startedAt"]:
                    try:
                        frozen.resume()
                    except psutil.NoSuchProcess:
                        pass
        else:
            if inspect_process_identity(identity) == "alive":
                os.kill(identity["pid"], signal.SIGCONT)

    def client(self):
        return BoardClient(self.directory, autostart=False)

    def command(self, name: str):
        started = self.directory / f"{name}.started"
        release = self.directory / f"{name}.release"
        script = ("import pathlib,time\n"
                  f"pathlib.Path({str(started)!r}).touch()\n"
                  f"release=pathlib.Path({str(release)!r})\n"
                  "while not release.exists(): time.sleep(.05)\n"
                  "print('released after service restart', flush=True)\n")
        submitted = self.submit_execution(**{
            "requestId": name, "task": "Wait behind a private gate",
            "cwd": str(self.workdir(name)), "adapter": "command",
            "argv": [sys.executable, "-c", script], "expectedSeconds": 1800,
        })["task"]
        run_id = submitted["runId"]
        self.assertTrue(wait_for(started.exists, timeout=60),
                        f"command did not start: {submitted}")
        view = wait_for(lambda: self._running(run_id), timeout=30)
        self.assertIsNotNone(view, self.client().get(runId=run_id))
        return run_id, release, view["selectedAttempt"]

    def _running(self, run_id: str):
        view = self.client().get(runId=run_id)
        attempt = view.get("selectedAttempt") or {}
        if attempt.get("processIdentity") and attempt.get("executionState") == "executing":
            return view
        return None

    def restart(self, daemon):
        endpoint = _read_endpoint(self.directory)
        self.assertIsNotNone(endpoint)
        reply = _request(endpoint, "service_control", {"action": "restart", 'note': "private recovery test"},
                         state_dir=self.directory)
        self.assertTrue(reply["restarting"], reply)
        self.assertTrue(reply["executionsPreserved"], reply)
        self.assertEqual(daemon.wait(timeout=25), 0)

    def execution_dir(self, run_id, attempt_id, generation=1):
        node = NodeEvidence(self.directory)
        binding = node.binding | {"taskId": run_id, "attemptId": attempt_id, "generation": generation}
        return attempt_directory(node.root, binding) / "files"

    def assert_retained(self, run_id, attempt_id):
        view = self.client().get(runId=run_id)
        self.assertEqual(view["selectedAttempt"]["attemptId"], attempt_id)
        self.assertFalse(view["selectedAttempt"]["shutdownConfirmed"])
        store = BoardStore(self.directory)
        try:
            self.assertEqual(store.capacity_report()["totalActive"], 1)
            self.assertTrue(store.resource_claims())
        finally:
            store.db.close()
        return view

    def test_live_command_reconnects_and_cancel_settles(self):
        with self.daemon(env={"HMB_MAX_CONCURRENT": "1"}) as daemon:
            run_id, release, before = self.command("reconnect-cancel")
            identity = before["processIdentity"]
            self.restart(daemon)
        try:
            with self.daemon(env={"HMB_MAX_CONCURRENT": "1"}):
                attached = wait_for(lambda: self._running(run_id), timeout=30)
                self.assertIsNotNone(attached, self.client().get(runId=run_id))
                attempt = attached["selectedAttempt"]
                self.assertEqual(attempt["attemptId"], before["attemptId"])
                self.assertEqual(attempt["ownership"], "owned")
                self.assertEqual(attempt["processIdentity"], identity)
                self.assert_retained(run_id, before["attemptId"])
                self.assertTrue(self.client().cancel(runId=run_id, note="private test")["cancelRequested"])
                finished = wait_for(lambda: self._finished(run_id), timeout=35)
                self.assertIsNotNone(finished, self.client().get(runId=run_id))
                self.assertEqual(finished["state"], "cancelled")
                self.assertTrue(finished["shutdownConfirmed"])
                self.assertEqual(finished["terminationReason"], "unknown-stop")
        finally:
            release.touch()

    def test_normal_startup_has_no_unknown_state_connection_issue_or_reconnect_event(self):
        with self.daemon(env={"HMB_MAX_CONCURRENT": "1"}):
            run_id, release, before = self.command("normal-startup")
            try:
                self.assertIsNotNone(wait_for(lambda: self._live_bridge(run_id), timeout=30))
                running = self.client().get(runId=run_id)
                self.assertEqual(running["selectedAttempt"]["executionState"], "executing")
                self.assertEqual(running["selectedAttempt"]["ownership"], "owned")
                self.assertEqual(running["selectedAttempt"]["issues"], [])
                store = BoardStore(self.directory)
                try:
                    with store.db.read() as db:
                        events = db.execute("SELECT kind FROM events WHERE attempt_id=? AND kind IN"
                            " ('attempt.uncertain','execution.unknown','execution.connected',"
                            " 'execution.issue','execution.issue_resolved')", (before["attemptId"],)).fetchall()
                    self.assertEqual(events, [])
                finally:
                    store.db.close()
                release.touch()
                finished = wait_for(lambda: self._finished(run_id), timeout=35)
                self.assertIsNotNone(finished, self.client().get(runId=run_id))
                self.assertEqual(finished["state"], "completed")
                self.assertEqual(finished["selectedAttempt"]["issues"], [])
            finally:
                release.touch()

    def test_live_command_completes_after_replacement_service(self):
        with self.daemon(env={"HMB_MAX_CONCURRENT": "1"}) as daemon:
            run_id, release, before = self.command("reconnect-complete")
            self.restart(daemon)
        try:
            with self.daemon(env={"HMB_MAX_CONCURRENT": "1"}):
                attached = wait_for(lambda: self._running(run_id), timeout=30)
                self.assertIsNotNone(attached, self.client().get(runId=run_id))
                self.assertEqual(attached["selectedAttempt"]["attemptId"], before["attemptId"])
                release.touch()
                finished = wait_for(lambda: self._finished(run_id), timeout=35)
                self.assertIsNotNone(finished, self.client().get(runId=run_id))
                self.assertEqual(finished["state"], "completed")
                self.assertTrue(finished["shutdownConfirmed"])
                self.assertEqual(finished["selectedAttempt"]["attemptId"], before["attemptId"])
                self.assertEqual(finished["selectedAttempt"]["result"]["status"], "ok")
        finally:
            release.touch()

    def _finished(self, run_id):
        view = self.client().get(runId=run_id)
        return view if view.get("attemptState") == "finished" and view["shutdownConfirmed"] else None

    def test_execution_dead_during_restart_is_settled(self):
        with self.daemon(env={"HMB_MAX_CONCURRENT": "1"}) as daemon:
            run_id, release, before = self.command("dead-during-restart")
            identity = before["processIdentity"]
            self.restart(daemon)
        try:
            self.assertEqual(inspect_process_identity(identity), "alive")
            if os.name == "nt":
                self.assertEqual(process_start(identity["pid"], include_exited=False), identity["startedAt"])
                psutil.Process(identity["pid"]).kill()
            else:
                os.killpg(identity["pid"], signal.SIGKILL)
            with self.daemon(env={"HMB_MAX_CONCURRENT": "1"}):
                finished = wait_for(lambda: self._finished(run_id), timeout=35)
                self.assertIsNotNone(finished, self.client().get(runId=run_id))
                self.assertEqual(finished["selectedAttempt"]["attemptId"], before["attemptId"])
                self.assertEqual(finished["state"], "failed")
                self.assertEqual(finished["terminationReason"], "interrupted")
        finally:
            release.touch()

    def test_frozen_execution_is_retained_then_forced_after_durable_stop_window(self):
        identity = None
        frozen_process = None
        release = self.directory / "frozen-execution.release"
        try:
            with self.daemon(env={"HMB_MAX_CONCURRENT": "1"}) as daemon:
                run_id, release, before = self.command("frozen-execution")
                identity = before["processIdentity"]
                self.assertEqual(inspect_process_identity(identity), "alive")
                frozen_process = self.freeze_execution(identity)
                # A crashed service cannot wait for the frozen endpoint's long call.
                daemon.kill()
                self.assertIsNotNone(daemon.wait(timeout=10))
            with self.daemon(env={"HMB_MAX_CONCURRENT": "1"}):
                self.assert_retained(run_id, before["attemptId"])
                cancelled_at = time.monotonic()
                self.assertTrue(self.client().cancel(runId=run_id, note="frozen private execution")["cancelRequested"])
                finished = wait_for(lambda: self._finished(run_id), timeout=30)
                self.assertIsNotNone(finished, self.client().get(runId=run_id))
                self.assertGreaterEqual(time.monotonic() - cancelled_at, 7.5)
                self.assertIsNotNone(finished["selectedAttempt"]["forceRequestedAt"])
                self.assertTrue(finished["shutdownConfirmed"])
                self.assertEqual(inspect_process_identity(identity), "identity-absent")
        finally:
            release.touch()
            if identity is not None and inspect_process_identity(identity) == "alive":
                self.resume_execution(identity, frozen_process)
                wait_for(lambda: inspect_process_identity(identity) == "identity-absent", timeout=5)
                kill_verified_process_session(identity)
            for journal in native_path(self.directory).glob("local-node/attempts/*/files/native-process-journal-*.json"):
                for native in json.loads(journal.read_text(encoding="utf-8"))["identities"]:
                    kill_verified_process_session(native)

    def test_bad_private_endpoint_does_not_release_the_node_owned_attempt(self):
        from hey_my_buddy.errors import BoardError

        with self.daemon(env={"HMB_MAX_CONCURRENT": "1"}) as daemon:
            run_id, release, before = self.command("bad-endpoint")
            endpoint = self.execution_dir(run_id, before["attemptId"]) / "execution-live.json"
            original = native_path(endpoint).read_bytes()
            corrupted = json.loads(original)
            corrupted["token"] = "0" * 64 if corrupted["token"] != "0" * 64 else "1" * 64
            native_path(endpoint).write_text(json.dumps(corrupted), encoding="utf-8", newline="\n")
            self.restart(daemon)
        try:
            with self.daemon(env={"HMB_MAX_CONCURRENT": "1"}):
                node = NodeEvidence(self.directory)
                fact = node.binding | {"taskId": run_id, "attemptId": before["attemptId"],
                                       "generation": before["generation"]}
                self.assert_retained(run_id, before["attemptId"])
                from hey_my_buddy.buddy.node.ledger import Attempt
                from hey_my_buddy.buddy.node.supervisor import Supervisor

                supervisor = Supervisor(node.root, SimpleNamespace(capacity=1), None, None,
                                        board_state=self.directory, local_board_id=node.binding["boardId"])
                self.addCleanup(supervisor.close)
                key = Attempt.from_fact(fact)
                live = supervisor.live_endpoint(key)
                try:
                    with self.assertRaises(BoardError) as denied:
                        live.observe(limit=1, timeout_ms=100)
                    self.assertEqual(denied.exception.code, "LIVE_UNAVAILABLE")
                    self.assertIn("Execution live identity refused", denied.exception.details["cause"])
                finally:
                    live.close()
                self.assertFalse(node.query_attempt(fact)["stopped"])
                native_path(endpoint).write_bytes(original)
                live = supervisor.live_endpoint(key)
                try:
                    observation = live.observe(limit=1, timeout_ms=100)
                    self.assertIn("observed", observation)
                finally:
                    live.close()
                self.assertEqual(list(native_path(attempt_directory(node.root, fact)).glob("inquiry-*.json")), [])
                release.touch()
                self.assertIsNotNone(wait_for(lambda: self._finished(run_id), timeout=35))
        finally:
            if native_path(endpoint).exists():
                native_path(endpoint).write_bytes(original)
            release.touch()

    def offline_router(self):
        """An ACP fixture waits on a private gate before returning one legal answer."""
        fixture = Path(__file__).resolve().parents[2] / "buddy/harnesses/dsh/fixtures/workflow_agent.py"
        gate = self.directory / "router.release"
        started = self.directory / "router.started"
        candidate = "dsh:deepseek-official:deepseek-v4-pro:max"
        script = self.directory / "fixture-router.py"
        script.write_text(
            "import importlib.util,json,os,sys,time\n"
            "from pathlib import Path\n"
            f"spec=importlib.util.spec_from_file_location('fixture_agent', {str(fixture)!r})\n"
            "module=importlib.util.module_from_spec(spec)\n"
            "spec.loader.exec_module(module)\n"
            "class GatedAgent(module.WorkflowAgent):\n"
            "    def run_micro_task_prompt(self, message):\n"
            "        if self.prompt_sections(message)[0]:\n"
            f"            root=Path({str(self.directory)!r})\n"
            "            (root/'worker.started').touch()\n"
            "            while not (root/'worker.release').exists(): time.sleep(.05)\n"
            "            return super().run_micro_task_prompt(message)\n"
            f"        root=Path({str(self.directory)!r})\n"
            "        (root/'router.started').touch()\n"
            "        while not (root/'router.release').exists(): time.sleep(.05)\n"
            f"        self.submitted_decision={{'domainNodeId':None,'taskType':'change','buddyId':{candidate!r},'note':'offline fixture choice','evidence':[]}}\n"
            "        self.final_answers=['Done.']\n"
            "        return module.fake_agent.FakeAgent.run_final_prompt(self,message)\n"
            "module.WorkflowAgent=GatedAgent\n"
            f"sys.argv[1:1] = ['--fixture-root', {str(self.directory)!r}]\n"
            "raise SystemExit(module.main())\n", encoding="utf-8", newline="\n"
        )
        entry = make_fake_executable(self.directory / "harness-bin", "dsh", source=script)
        self.catalog_fixture()
        store = BoardStore(self.directory)
        try:
            store.initialize()
            first = "dsh:deepseek-official:deepseek-flash:max"
            with store.db.write() as db:
                for buddy_id, model in ((first, "deepseek-flash"), (candidate, "deepseek-v4-pro")):
                    seed_buddy(db, buddy_id=buddy_id, harness="dsh", provider="deepseek-official",
                               model=model, effort="max", now=store.now())
                settings = {**router.configuration(db), "routerBuddyIds": [first],
                            "defaultRoutingMode": "fast"}
                router._write_settings(db, settings)
        finally:
            store.db.close()
        return entry, started, gate, candidate

    def select_offline_router(self, request_id, task):
        """Admit a development-only Router selection through its internal owner."""
        store = BoardStore(self.directory)
        try:
            return store.decisions.request_select({"requestId": request_id, "task": task, "expectedSeconds": 1800})
        finally:
            store.db.close()

    def codex_router(self, candidate):
        """A gated offline Codex Router: silent until its gate file appears.

        Codex carries no model-start declaration, so the start wait still
        judges it. The fake emits nothing at all until the gate exists — the
        silent first step the wait exists to cancel — and then returns one
        routing answer naming the candidate. The gated model/list serves a
        second effort, so one CLI stands behind two Router buddies.
        """
        fixture = Path(__file__).resolve().parents[2] / "buddy/harnesses/codex/fixtures/no_tool_codex.py"
        gate = self.directory / "codex.release"
        started = self.directory / "codex.started"
        answer = json.dumps({"domainNodeId": None, "taskType": "change", "buddyId": candidate,
                             "note": "offline fixture choice", "evidence": []})
        script = self.directory / "fixture-codex-router.py"
        script.write_text(
            "import os, runpy, sys\n"
            f"sys.path.insert(0, {str(fixture.parent)!r})\n"
            "os.environ['HMB_CODEX_FIXTURE_CASE'] = 'gated'\n"
            f"os.environ['HMB_CODEX_FIXTURE_STATE'] = {str(self.directory / 'codex-trace.json')!r}\n"
            f"os.environ['HMB_CODEX_FIXTURE_GATE'] = {str(gate)!r}\n"
            f"os.environ['HMB_CODEX_FIXTURE_STARTED'] = {str(started)!r}\n"
            f"os.environ['HMB_CODEX_FIXTURE_ANSWER'] = {answer!r}\n"
            f"runpy.run_path({str(fixture)!r}, run_name='__main__')\n", encoding="utf-8", newline="\n")
        return make_fake_executable(self.directory / "codex-bin", "codex", source=script), started, gate

    def install_codex_router_board(self, *, routers, candidate, wait=None):
        """Catalog, buddies and settings for Codex Routers over the dsh catalog.

        The candidate stays the offline dsh fixture's model, so a completed
        selection still names it; only the Router plane runs on Codex.
        """
        payload = {**FIXTURE_CATALOG, "providers": [*FIXTURE_CATALOG["providers"], {
            "provider": "openai", "displayName": "Fixture Codex", "harness": "codex",
            "efforts": ["low", "high"], "models": [{"id": "fixture-model", "name": "Fixture Model",
                                                    "description": "offline codex router model",
                                                    "contextWindow": 1000000,
                                                    "inputModalities": ["text"]}]}]}
        self.catalog_fixture(payload)
        store = BoardStore(self.directory)
        try:
            store.initialize()
            with store.db.write() as db:
                for buddy_id, harness, provider, model, effort in (*routers, candidate):
                    seed_buddy(db, buddy_id=buddy_id, harness=harness, provider=provider,
                               model=model, effort=effort, now=store.now())
                settings = {**router.configuration(db), "routerBuddyIds": [item[0] for item in routers],
                            "defaultRoutingMode": "fast"}
                if wait is not None:
                    settings["modelResponseWaitSeconds"] = wait
                router._write_settings(db, settings)
        finally:
            store.db.close()

    def test_scheduler_leaves_wait_timeout_to_execution_and_router_fails_over(self):
        # The Routers are Codex, a harness without a model-start declaration,
        # so the start wait still judges them: the first Router's silent gated
        # step is cancelled by the execution process itself (never by the
        # scheduler) and the service fails over to the next Router in the list.
        candidate = "dsh:deepseek-official:deepseek-v4-pro:max"
        first = "codex:openai:fixture-model:low"
        second = "codex:openai:fixture-model:high"
        script, started, release = self.codex_router(candidate)
        self.install_codex_router_board(
            routers=[(first, "codex", "openai", "fixture-model", "low"),
                     (second, "codex", "openai", "fixture-model", "high")],
            candidate=(candidate, "dsh", "deepseek-official", "deepseek-v4-pro", "max"), wait=3)
        environment = {"HMB_MAX_CONCURRENT": "1", "HMB_CODEX_CLI": str(script)}
        try:
            with self.daemon(env=environment):
                created = self.select_offline_router("router-wait-failover", "Choose after a model start timeout")
                run_id = created["runId"]
                def trial_changed():
                    view = self.client().call("selection_get", {"decisionId": created["decisionId"]})["decision"]
                    if view["runId"] != run_id or view["status"] in ("failed", "cancelled", "needs-host"):
                        return view
                    return None
                next_dispatch = wait_for(trial_changed, timeout=45)
                self.assertIsNotNone(next_dispatch, self.client().get(runId=run_id))
                self.assertNotEqual(next_dispatch["runId"], run_id, next_dispatch)
                self.assertEqual(next_dispatch["routerBuddyId"], second)
                self.assertGreater(len(next_dispatch["routerTrials"]), 1, next_dispatch)
                self.assertEqual(next_dispatch["routerTrials"][0]["code"], "router-not-responding")
                self.assertEqual(next_dispatch["routerTrials"][1]["buddyId"], second)
                first_task = self.client().get(runId=run_id)
                first_attempt = first_task["selectedAttempt"]
                self.assertEqual(first_task["state"], "failed", first_task)
                self.assertEqual(first_task["terminationReason"], "deadline")
                self.assertIsNone(first_attempt["cancelRequestedAt"])
                self.assertIsNone(first_attempt["forceRequestedAt"])
                result = first_attempt["result"]["result"]
                self.assertEqual(result["code"], "router-not-responding")
                self.assertIs(result["modelResponded"], False)
                self.assertNotIn("seconds", result)
                release.touch()
                decision = wait_for(lambda: self._completed_decision(created["decisionId"]), timeout=30)
                self.assertIsNotNone(decision, self.client().call("selection_get", {"decisionId": created["decisionId"]}))
                self.assertEqual(decision["buddyId"], candidate)
                health = self.client().call("health", {})["routingHealth"]
                record = next(row for row in health["routers"] if row["buddyId"] == first)
                self.assertEqual(record["windowNotRespondingCount"], 1)
                self.assertEqual(record["lastError"]["code"], "router-not-responding")
        finally:
            release.touch()
        self.assertTrue(started.exists(), "the gated Codex Router never received its prompt")

    def test_router_result_after_restart_uses_frozen_decision_and_budget(self):
        # Codex carries no model-start declaration, so its Router still owns a
        # start wait and publishes the budget fallback file the restart must
        # find frozen, alongside the frozen decision.
        candidate = "dsh:deepseek-official:deepseek-v4-pro:max"
        router_id = "codex:openai:fixture-model:low"
        script, started, release = self.codex_router(candidate)
        self.install_codex_router_board(
            routers=[(router_id, "codex", "openai", "fixture-model", "low")],
            candidate=(candidate, "dsh", "deepseek-official", "deepseek-v4-pro", "max"))
        environment = {"HMB_MAX_CONCURRENT": "1", "HMB_CODEX_CLI": str(script)}
        with self.daemon(env=environment) as daemon:
            created = self.select_offline_router("router-reconnect", "Choose an offline fixture buddy")
            self.assertTrue(wait_for(started.exists, timeout=60), created)
            self.assertFalse((self.directory / "sessions").exists(), "ungrouped selections do not record sessions")
            run_id = created["runId"]
            before = self.client().get(runId=run_id)["selectedAttempt"]
            self.assertIsNotNone(before["processIdentity"])
            budget = self.execution_dir(run_id, before["attemptId"], before["generation"]) / "execution-budget.json"
            self.assertTrue(wait_for(native_path(budget).exists, timeout=15))
            original_budget = json.loads(native_path(budget).read_text(encoding="utf-8"))
            self.restart(daemon)
        try:
            with self.daemon(env=environment):
                attached = wait_for(lambda: self._running(run_id), timeout=30)
                self.assertIsNotNone(attached, self.client().get(runId=run_id))
                self.assertEqual(attached["selectedAttempt"]["attemptId"], before["attemptId"])
                self.assertEqual(json.loads(native_path(budget).read_text(encoding="utf-8")), original_budget)
                self.assertNotEqual(self.client().call("selection_get", {
                    "decisionId": created["decisionId"]})["decision"]["status"], "completed")
                release.touch()
                decision = wait_for(lambda: self._completed_decision(created["decisionId"]), timeout=45)
                self.assertIsNotNone(decision, self.client().call("selection_get", {
                    "decisionId": created["decisionId"]}))
                self.assertEqual(decision["buddyId"], candidate)
                self.assertEqual(self.client().get(runId=run_id)["selectedAttempt"]["attemptId"],
                                 before["attemptId"])
        finally:
            release.touch()

    def test_reconnected_router_budget_forces_frozen_execution_after_eight_seconds(self):
        # The budget file an undeclared harness's Router publishes is the
        # service's fallback deadline: after a restart it still forces a frozen
        # execution whose own process went silent.
        candidate = "dsh:deepseek-official:deepseek-v4-pro:max"
        router_id = "codex:openai:fixture-model:low"
        script, started, release = self.codex_router(candidate)
        self.install_codex_router_board(
            routers=[(router_id, "codex", "openai", "fixture-model", "low")],
            candidate=(candidate, "dsh", "deepseek-official", "deepseek-v4-pro", "max"))
        environment = {"HMB_MAX_CONCURRENT": "1", "HMB_CODEX_CLI": str(script)}
        identity = None
        frozen_process = None
        try:
            with self.daemon(env=environment) as daemon:
                created = self.select_offline_router("router-deadline", "Choose behind a frozen gate")
                self.assertTrue(wait_for(started.exists, timeout=60), created)
                self.assertFalse((self.directory / "sessions").exists(), "ungrouped selections do not record sessions")
                run_id = created["runId"]
                attempt = self.client().get(runId=run_id)["selectedAttempt"]
                identity = attempt["processIdentity"]
                budget = self.execution_dir(run_id, attempt["attemptId"], attempt["generation"]) / "execution-budget.json"
                self.assertTrue(wait_for(native_path(budget).exists, timeout=15))
                self.restart(daemon)
            with self.daemon(env=environment):
                attached = wait_for(lambda: self._running(run_id), timeout=30)
                self.assertIsNotNone(attached, self.client().get(runId=run_id))
                self.assertEqual(attached["selectedAttempt"]["ownership"], "owned")
                self.assertEqual(inspect_process_identity(identity), "alive")
                frozen_process = self.freeze_execution(identity)
                material = json.loads(native_path(budget).read_text(encoding="utf-8"))
                expired_at = time.monotonic()
                material["deadline"] = expired_at
                fsync_json(budget, material)
                forced = wait_for(lambda: self.client().get(runId=run_id)["selectedAttempt"].get("forceRequestedAt"),
                                  timeout=35)
                self.assertIsNotNone(forced)
                final = wait_for(lambda: self._finished(run_id), timeout=45)
                self.assertIsNotNone(final, self.client().get(runId=run_id))
                selected = final["selectedAttempt"]
                self.assertEqual(selected["forceReason"], "deadline")
                self.assertEqual(selected["attemptId"], attempt["attemptId"])
                self.assertGreaterEqual(time.monotonic() - expired_at, 7.5)
                self.assertTrue(selected["shutdownConfirmed"])
                decision = self.client().call("selection_get", {
                    "decisionId": created["decisionId"], "includeAudit": True})["decision"]
                self.assertEqual(decision["status"], "failed")
                self.assertIsNone(decision["output"])
        finally:
            release.touch()
            if identity is not None and inspect_process_identity(identity) == "alive":
                self.resume_execution(identity, frozen_process)
                wait_for(lambda: inspect_process_identity(identity) == "identity-absent", timeout=5)
                kill_verified_process_session(identity)
            for journal in native_path(self.directory).glob("local-node/attempts/*/files/native-process-journal-*.json"):
                for native in json.loads(journal.read_text(encoding="utf-8"))["identities"]:
                    kill_verified_process_session(native)

    def test_restarted_dsh_router_has_no_budget_and_no_scheduler_deadline(self):
        # DSH is declared unable to show the model's start, so its Router runs
        # without the start wait and never publishes the budget fallback file:
        # a reconnected execution gets no scheduler deadline and is never
        # cancelled for silence — the harness's own stream idle timeout is the
        # only bound, and the gate releases this one into a completed answer.
        script, started, release, candidate = self.offline_router()
        store = BoardStore(self.directory)
        try:
            with store.db.write() as db:
                router._write_settings(db, {**router.configuration(db),
                                            "modelResponseWaitSeconds": 3})
        finally:
            store.db.close()
        environment = {"HMB_MAX_CONCURRENT": "1", "HMB_DSH_CLI": str(script)}
        try:
            with self.daemon(env=environment) as daemon:
                created = self.select_offline_router("router-dsh-nowait", "Choose behind the dsh gate")
                run_id = created["runId"]
                self.assertTrue(wait_for(started.exists, timeout=60), created)
                attempt = self.client().get(runId=run_id)["selectedAttempt"]
                budget = self.execution_dir(run_id, attempt["attemptId"], attempt["generation"]) / "execution-budget.json"
                self.restart(daemon)
            with self.daemon(env=environment):
                attached = wait_for(lambda: self._running(run_id), timeout=30)
                self.assertIsNotNone(attached, self.client().get(runId=run_id))

                def deadline_or_stop():
                    # The span in which a published budget deadline would have
                    # forced this execution is the configured wait plus its
                    # grace; neither may happen and no file may appear.
                    selected = self.client().get(runId=run_id)["selectedAttempt"]
                    if selected.get("forceRequestedAt") or selected.get("cancelRequestedAt"):
                        return "stopped"
                    return "budget" if native_path(budget).exists() else None

                self.assertIsNone(wait_for(deadline_or_stop, timeout=16),
                                  self.client().get(runId=run_id))
                release.touch()
                decision = wait_for(lambda: self._completed_decision(created["decisionId"]), timeout=45)
                self.assertIsNotNone(decision, self.client().call("selection_get",
                                                                   {"decisionId": created["decisionId"]}))
                self.assertEqual(decision["buddyId"], candidate)
        finally:
            release.touch()

    def _completed_decision(self, decision_id):
        decision = self.client().call("selection_get", {"decisionId": decision_id})["decision"]
        return decision if decision["status"] == "completed" else None

    def test_host_wrap_up_deadline_survives_restart_and_forces_at_expiry(self):
        script, _router_started, router_release, _candidate = self.offline_router()
        worker_started = self.directory / "worker.started"
        worker_release = self.directory / "worker.release"
        environment = {"HMB_MAX_CONCURRENT": "1", "HMB_DSH_CLI": str(script)}
        repo = self.workdir("worker-repo")
        for command in (("init", "-q", "-b", "main"),
                        ("config", "user.email", "buddy@example.invalid"),
                        ("config", "user.name", "Buddy Test")):
            subprocess.run(["git", *command], cwd=repo, check=True, capture_output=True)
        (repo / "tracked.txt").write_text("private fixture\n", encoding="utf-8", newline="\n")
        subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
        subprocess.run(["git", "commit", "-q", "-m", "fixture"], cwd=repo,
                       check=True, capture_output=True)
        identity = None
        frozen_process = None
        try:
            with self.daemon(env=environment) as daemon:
                submitted = self.client().call("workflow_submit", {
                     "macroTaskId": "standalone", "title": "worker-wrap-up",
                    "task": "Complete a gated offline fixture turn", "cwd": str(repo),
                    "buddy": "local / dsh / deepseek-official / deepseek-flash / max", "checkout": "existing",
                    "access": "write", "inputs": [], "writeScope": ["."], "expectedSeconds": 120})
                run_id = submitted["runId"]
                self.assertTrue(wait_for(worker_started.exists, timeout=60), submitted)
                before_view = wait_for(lambda: self._running(run_id), timeout=30)
                self.assertIsNotNone(before_view, self.client().get(runId=run_id))
                before = before_view["selectedAttempt"]
                identity = before["processIdentity"]
                self.restart(daemon)
            with self.daemon(env=environment):
                attached = wait_for(lambda: self._running(run_id), timeout=30)
                self.assertIsNotNone(attached, self.client().get(runId=run_id))
                self.assertEqual(attached["selectedAttempt"]["attemptId"], before["attemptId"])
                bridge = wait_for(lambda: self._live_bridge(run_id), timeout=20)
                self.assertIsNotNone(bridge)
                self.assertEqual(inspect_process_identity(identity), "alive")
                frozen_process = self.freeze_execution(identity)
                self.client().call("workflow_interrupt", {"runId": run_id})
                stopped = self.client().get(runId=run_id)["selectedAttempt"]
                self.assertEqual(stopped["stopInitiator"], "host")
                self.assertIsNotNone(stopped["graceDeadline"], stopped)
                store = BoardStore(self.directory)
                try:
                    with store.db.write() as db:
                        db.execute("UPDATE attempts SET grace_deadline=? WHERE attempt_id=?",
                                   ("2000-01-01T00:00:00.000Z", before["attemptId"]))
                finally:
                    store.db.close()
                forced = wait_for(lambda: self.client().get(runId=run_id)["selectedAttempt"].get("forceRequestedAt"),
                                  timeout=35)
                self.assertIsNotNone(forced)
                terminal = wait_for(lambda: self._finished(run_id), timeout=45)
                self.assertIsNotNone(terminal, self.client().get(runId=run_id))
                self.assertEqual(terminal["state"], "interrupted")
                self.assertTrue(terminal["shutdownConfirmed"])
                self.assertEqual(terminal["selectedAttempt"]["forceReason"], "grace-expired")
        finally:
            worker_release.touch()
            router_release.touch()
            if identity is not None and inspect_process_identity(identity) == "alive":
                self.resume_execution(identity, frozen_process)
                wait_for(lambda: inspect_process_identity(identity) == "identity-absent", timeout=5)
                kill_verified_process_session(identity)
            for journal in native_path(self.directory).glob("local-node/attempts/*/files/native-process-journal-*.json"):
                for native in json.loads(journal.read_text(encoding="utf-8"))["identities"]:
                    kill_verified_process_session(native)

    def _live_bridge(self, run_id):
        observed = self.client().call("inquiry_observe", {"runId": run_id, "timeoutMs": 1000})
        return observed["bridge"] if observed["bridge"]["enabled"] else None
