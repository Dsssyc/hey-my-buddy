"""Shared harness for the antigravity run-seam tests: one private root per test.

Every test creates its materials inside its own ``TemporaryDirectory`` under the
check runner's private temp root (``HMB_CHECKS_TMPDIR``, which the check suite
provides and a direct focused run must set itself). The fake ``agy`` is launched
through the same ``launch_for`` seam the installed command resolves through, with
``HOME`` pinned to the test's private directory: the user's own Antigravity store
is never read, and the fake's synthetic store lives under that private ``HOME``.
The fixture is removed during teardown once the child group's stop is confirmed.
"""
from __future__ import annotations

import json
import os
import queue
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

from hey_my_buddy.buddy.harnesses import run_contract
from hey_my_buddy.buddy.harnesses.antigravity import native_run
from hey_my_buddy.buddy.harnesses.antigravity.native_run import prepare_services
from hey_my_buddy.buddy.harnesses.base import BoundSessionServices
from hey_my_buddy.buddy.harnesses.c_two_live import CTwoLiveEndpoint
from hey_my_buddy.buddy.roles import worker_services
from hey_my_buddy.protocol.live import InquiryPayload, LiveRequest
from hey_my_buddy.protocol.turn_checkpoint import input_hash
from hey_my_buddy.protocol.turn_output import validate_outcome

FAKE_AGY = Path(__file__).resolve().parent / "fixtures" / "fake_agy.py"

#: The one provider name every Antigravity account model shares.
PROVIDER = "antigravity"
#: A model with thought levels and a thought level the account lists for it.
BUDDY = {"provider": PROVIDER, "model": "gemini-4-pro", "effort": "high"}

SCHEMA = {"type": "object", "properties": {"choice": {"type": "string", "enum": ["a"]}},
          "required": ["choice"], "additionalProperties": False}

FAST_TIMEOUT = 30


class FakeLive:
    """The controller's live endpoint as the inquiry owner's consumer sees it.

    Only the surface the owner thread touches is real: queued Host requests go
    out through ``consume_request`` and the owner's replies are kept. Every
    publication the endpoint would make is a no-op stand-in.
    """

    def __init__(self, identity: run_contract.RunIdentity):
        self.requests: queue.Queue = queue.Queue()
        self.replies: dict = {}
        self.endpoint = mock.Mock(spec=CTwoLiveEndpoint)
        self.endpoint.identity = identity
        self.endpoint.consume_request = self._consume
        self.endpoint.settle_request = lambda request_id, reply: self.replies.__setitem__(request_id, reply)

    def _consume(self, timeout_s: float = 0.1):
        try:
            return self.requests.get(timeout=timeout_s)
        except queue.Empty:
            return None

    def ask(self, question: str, *, question_id: str | None = None) -> None:
        identity = self.endpoint.identity
        self.requests.put(LiveRequest(
            identity=identity, request_id="live-" + uuid.uuid4().hex[:8], kind="inquiry",
            payload=InquiryPayload(question_id=question_id or "inq-" + uuid.uuid4().hex[:8], question=question)))


class AntigravityRunCase(unittest.TestCase):
    """One private per-test root; the fake agy launched like the installed one."""

    def setUp(self):
        container = tempfile.TemporaryDirectory(
            prefix="antigravity-native-", dir=os.environ.get("HMB_CHECKS_TMPDIR", tempfile.gettempdir()))
        self.addCleanup(container.cleanup)
        self.base = Path(container.name).resolve()
        self.state_dir = self.base / "state"
        self.root = self.base / "native-root"
        self.home = self.base / "home"
        self.logs = self.root / "logs"
        self.store = self.home / ".gemini" / "antigravity-cli"
        self.home.mkdir(mode=0o700)
        self.logs.mkdir(mode=0o700, parents=True)
        self.agent_log_path = self.logs / "fake-agy.log"
        self.cwd = self.base / "checkout"
        self.cwd.mkdir(mode=0o700)
        (self.cwd / "probe.txt").write_text("fixture file text\n", encoding="utf-8", newline="\n")
        self.prompt_mode = "micro-task"
        self.scenario = "completed"
        self.extra_agent_args: list[str] = []
        self.launches: list[dict] = []
        self.run_logs: list[Path] = []
        # A run inherits HOME by contract; these tests pin it to this test's
        # private directory: it models the user's home, outside native evidence.
        environment = mock.patch.dict(os.environ, {"HOME": str(self.home), "USERPROFILE": str(self.home)})
        environment.start()
        self.addCleanup(environment.stop)
        patcher = mock.patch.object(native_run, "launch_for", side_effect=lambda harness, environment: self.launch())
        patcher.start()
        self.addCleanup(patcher.stop)

    def login(self) -> None:
        """The synthetic store of a logged-in account."""
        self.store.mkdir(mode=0o700, parents=True, exist_ok=True)
        (self.store / "login.json").write_text("{}\n", encoding="utf-8", newline="\n")

    def agent_argv(self) -> list[str]:
        return [sys.executable, str(FAKE_AGY), "--log", str(self.agent_log_path),
                "--fixture-root", str(self.base), "--store", str(self.store),
                "--prompt-mode", self.prompt_mode, "--scenario", self.scenario, *self.extra_agent_args]

    def launch(self) -> tuple[list[str], dict]:
        # Every process writes its own log: a resumed session spans two of them.
        self.agent_log_path = self.logs / f"fake-agy-{len(self.launches)}.log"
        self.run_logs.append(self.agent_log_path)
        argv = self.agent_argv()
        self.launches.append({"argv": argv})
        return argv, {}

    def fast_request(self, prompt: str, *, scope: str = "none", timeout: int = FAST_TIMEOUT,
                     schema: dict | None = SCHEMA, buddy: dict | None = None) -> run_contract.RunRequest:
        return run_contract.RunRequest(
            identity=run_contract.RunIdentity(task_id="task", attempt_id=f"attempt-{uuid.uuid4().hex[:8]}",
                                              generation=1, invocation_id=uuid.uuid4().hex),
            harness="antigravity",
            session_record_path=str(self.base / f"session-{uuid.uuid4().hex}.jsonl"),
            buddy=run_contract.RunBuddy(**(buddy or BUDDY)),
            cwd=str(self.cwd),
            private_state=run_contract.PrivateStatePaths(
                state_dir=str(self.state_dir),
                invocation_root=str(self.base / f"invocation-{uuid.uuid4().hex[:8]}"),
                native_root=str(self.root)),
            input_text=prompt, permission=scope,
            output_schema=run_contract.FrozenJson.from_value(schema or {}, "schema",
                                                             maximum=run_contract.MAX_SCHEMA_BYTES),
            budget=run_contract.RunBudget(timeout_seconds=timeout))

    def worker_request(self, *, timeout: int | None = FAST_TIMEOUT, inquiry: bool = True,
                       continuation=None, native_root=None, level="write", buddy: dict | None = None,
                       task_text="fixture task", context=None, turn=None
                       ) -> tuple[run_contract.RunRequest, BoundSessionServices, dict]:
        """The micro task binding: a real mount, the real role validator and prompt.

        The binding is assembled through exactly the shared role controller's
        parameter set, including the stderr mirror path the micro task projection
        consumes. ``inquiry`` mounts the realtime channel the way the role passes
        this attempt's inquiry paths.
        """
        selected = buddy or BUDDY
        turn_input = {"version": 3, "taskId": "task", "attemptId": "attempt", "generation": 1,
                      "turnId": "turn-1", "context": dict(context or {}),
                      "executionWorkspace": {"path": str(self.cwd), "access": level}}
        turn_input.update(turn or {})
        identity = {"taskId": turn_input["taskId"], "attemptId": turn_input["attemptId"],
                    "generation": turn_input["generation"], "turnId": turn_input["turnId"]}
        attention = self.base / f"attention-{uuid.uuid4().hex[:8]}.json"
        invocation = self.base / f"worker-invocation-{uuid.uuid4().hex[:8]}"
        inquiry_credentials = None
        if inquiry:
            inquiry_credentials = {
                "resultsPath": str(self.base / f"inquiry-{uuid.uuid4().hex[:8]}.results.jsonl"),
                "errorPath": str(self.base / f"inquiry-{uuid.uuid4().hex[:8]}.error.json")}
        bound = prepare_services(
            invocation_root=invocation, identity=identity, input_sha256=input_hash(turn_input),
            attention_path=attention, session_tools=worker_services.session_tools(checkpoint=False),
            completion_tool="hey_my_buddy_finish_turn", validate_outcome=validate_outcome,
            inquiry=inquiry_credentials, inquiry_tools=("hey_my_buddy_answer_inquiry",),
            native_stderr=str(self.base / f"native-stderr-{uuid.uuid4().hex[:8]}.log"))
        mount = bound.services.mount
        self.turn_input = turn_input
        prompt = worker_services.micro_task_prompt(task_text, turn_input, mount.finish_tool,
                                                   answer_tool=mount.answer_tool if inquiry else None)
        request = run_contract.RunRequest(
            identity=run_contract.RunIdentity(
                task_id=identity["taskId"], attempt_id=identity["attemptId"],
                generation=identity["generation"], invocation_id=uuid.uuid4().hex,
                turn_id=identity["turnId"], input_sha256=input_hash(turn_input)),
            harness="antigravity",
            session_record_path=str(self.base / f"session-{uuid.uuid4().hex}.jsonl"),
            buddy=run_contract.RunBuddy(**selected),
            cwd=str(self.cwd),
            private_state=run_contract.PrivateStatePaths(state_dir=str(self.state_dir),
                                                        invocation_root=str(invocation),
                                                        native_root=str(native_root or self.root)),
            input_text=prompt, permission=level,
            output_schema=run_contract.FrozenJson.from_value(worker_services.OUTCOME_SCHEMA,
                                                             "schema", maximum=run_contract.MAX_SCHEMA_BYTES),
            budget=run_contract.RunBudget(timeout_seconds=timeout),
            continuation=continuation,
            session_services=(run_contract.SessionService(tool_names=list(mount.qualified_tools)),))
        return request, bound, mount

    def agent_log(self, run: int = -1) -> list[dict]:
        """One process's log entries; the latest process by default, none before a launch."""
        if not self.run_logs:
            return []
        path = self.run_logs[run]
        if not path.is_file():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def agent_events(self, name: str, run: int = -1) -> list[dict]:
        return [entry for entry in self.agent_log(run) if entry.get("event") == name]

    def announced_tools(self, run: int = -1) -> list[dict]:
        """The tool calls one process announced, as its frames carry them.

        Each is the installed agent's own frame: the canonical tool name in ``name`` and
        a human summary of different text in ``title``.
        """
        return [entry["raw"]["params"]["update"] for entry in self.agent_log(run)
                if entry.get("dir") == "out" and (entry.get("raw") or {}).get("method") == "session/update"
                and (entry["raw"]["params"].get("update") or {}).get("sessionUpdate") == "tool_call"]

    def methods(self, run: int = -1) -> list[str]:
        """Every client request one process answered, in arrival order."""
        return [entry["raw"]["method"] for entry in self.agent_log(run)
                if entry.get("dir") == "in" and (entry.get("raw") or {}).get("method")
                and "id" in entry["raw"]]

    def wait_for(self, predicate, timeout: float = 15.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            value = predicate()
            if value:
                return value
            time.sleep(0.02)
        return None
