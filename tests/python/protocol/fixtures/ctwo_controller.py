"""Owned, model-free processes for the service -> execution proof.

The simulated native child commits the journal before the execution publishes
facts. The actual execution process starts the inline role; only native
launch and collection are injected. No framing, process discovery or PID adoption.
All material is retained. Cooperative teardown addresses saved Popen objects.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import queue
import signal
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

from hey_my_buddy.buddy.harnesses.base import AdapterOutcome, ProcessHandle
from hey_my_buddy.buddy.harnesses.c_two_live import CTwoLiveEndpoint
from hey_my_buddy.buddy.harnesses.inquiry_bridge import InquiryBridge
from hey_my_buddy.protocol.live import (
    InquiryState, LiveCapabilities, LiveJournal, LiveObservation, LiveReply,
)
from hey_my_buddy.buddy.harnesses.run_contract import (
    RunEnd, RunResult, StopEvidence, StopLayer,
)
from hey_my_buddy.protocol.owned_process import owned_popen
from hey_my_buddy.protocol.process_identity import native_process_journal_active
from hey_my_buddy.buddy.roles import controller as role_seam, inline_run
from hey_my_buddy.buddy.roles.run_execution import WorkerRunExecutor
from hey_my_buddy.json_codec import canonical_json
from support import enable_fixture_buddy


BUDDY = dict(harness="dsh", provider="deepseek-official",
                     model="deepseek-flash", effort="off")
SELF = Path(__file__).resolve()


def emit(value):
    print(canonical_json(value), flush=True)


def exchange(process, value, *, timeout=180):
    """One bounded fixture-pipe exchange; this is not the SDK transport.

    Check the saved child while a thread performs blocking pipe I/O. The caller
    has one deadline even when a partial reply leaves that thread waiting.
    """
    if process.poll() is not None:
        raise RuntimeError(f"owned fixture exited with code {process.returncode}")
    deadline = time.monotonic() + timeout
    source, target = process.stdout.fileno(), process.stdin.fileno()
    payload = (canonical_json(value) + "\n").encode()
    result = queue.Queue(maxsize=1)

    def transfer():
        try:
            remaining_payload = payload
            while remaining_payload:
                remaining_payload = remaining_payload[os.write(target, remaining_payload):]
            reply = bytearray()
            while b"\n" not in reply:
                chunk = os.read(source, 4096)
                if not chunk:
                    raise RuntimeError("owned fixture closed its reply pipe")
                reply.extend(chunk)
                if len(reply) > 1024 * 1024:
                    raise RuntimeError("owned fixture reply exceeds its bound")
            line, _separator, extra = reply.partition(b"\n")
            if extra.strip():
                raise RuntimeError("owned fixture sent an unsolicited reply")
            result.put(json.loads(line))
        except Exception as error:
            result.put(error)

    worker = threading.Thread(target=transfer, daemon=True)
    if not hasattr(process, "fixture_exchange_threads"):
        process.fixture_exchange_threads = []
    process.fixture_exchange_threads.append(worker)
    worker.start()
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("owned fixture pipe exchange deadline expired")
        try:
            reply = result.get(timeout=min(remaining, 0.05))
        except queue.Empty:
            if process.poll() is not None:
                raise RuntimeError(f"owned fixture exited with code {process.returncode}")
            continue
        worker.join(1)
        if worker.is_alive():
            raise TimeoutError("owned fixture pipe thread did not stop")
        process.fixture_exchange_threads.remove(worker)
        if isinstance(reply, Exception):
            raise reply
        return reply


def join_exchanges(process):
    """Reap transfers after the owned child and its pipe writers have stopped."""
    for worker in getattr(process, "fixture_exchange_threads", ()):
        worker.join(5)
        if worker.is_alive():
            raise TimeoutError("owned fixture pipe thread remained after child shutdown")


def write_fact(path, value):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
        json.dump(value, stream, sort_keys=True)
        stream.flush()
        os.fsync(stream.fileno())


def read_execution_material(root):
    materials = list((root / "state").glob("local-node/attempts/*/*/*/*/*/files/execution-live.json"))
    if not materials:
        return None
    try:
        raw = materials[0].read_text(encoding="utf-8")
    except FileNotFoundError:
        # The execution retires its endpoint during normal shutdown. A glob is
        # not ownership of that file; absence is a valid status snapshot.
        return None
    return json.loads(raw)


def native(root):
    """A real subprocess, with EOF as its cooperative stop boundary."""
    signal.signal(signal.SIGTERM, signal.SIG_IGN)  # The pipe EOF owns this fixture's graceful exit.
    entries = 0
    try:
        for line in sys.stdin:
            request = json.loads(line)
            with (root / "native-journal.jsonl").open("a", encoding="utf-8", newline="\n") as stream:
                stream.write(canonical_json(request) + "\n")
                stream.flush()
                os.fsync(stream.fileno())
            entries += 1
            emit({"committed": True, "entries": entries})
    finally:
        write_fact(root / "native-stopped.json", {"pid": os.getpid(), "eofObserved": True})


class OneSlowCallEndpoint(CTwoLiveEndpoint):
    """Exercise native SDK per-call expiry without a second transport."""

    def observe_local(self, **arguments):
        if arguments.get("after_seq") == 999:
            time.sleep(0.2)
        return super().observe_local(**arguments)


def simulated_run(module, request, *, services, **options):
    """Inject only the native driver; production inline role owns the endpoint."""
    assert native_process_journal_active(), "execution must journal native process creation"
    root = Path(request.private_state.invocation_root)
    write_fact(root / "fixture-request.json", request.to_payload())
    endpoint = services.live
    bridge = InquiryBridge(identity={key: request.identity.to_payload()[key]
                                     for key in ("taskId", "attemptId", "generation", "turnId")},
                           journal_path=services.inquiry["resultsPath"],
                           error_factory=lambda _code, message: RuntimeError(message), event_metadata=lambda _message: {})
    bridge.start()
    bridge.activate("simulated-native")
    process = owned_popen([sys.executable, str(SELF), "native", "--root", str(root)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8", start_new_session=True)
    owned = ProcessHandle(process, log_paths={}, stop_channel="signal")
    try:
        endpoint.publish_observation(LiveObservation(ready=True, session_id="simulated-native",
            agent_status="active", supported=True, delivery_mode="cooperative-checkpoint"))
        while not (root / "finish.request").exists() and not options["cancelled"]():
            incoming = endpoint.consume_request(0.02)
            if incoming is None:
                continue
            committed = exchange(process, incoming.to_payload())
            if not committed["committed"]:
                raise AssertionError("native commit missing")
            queued = bridge._ask({"inquiryId": incoming.payload.question_id, "question": incoming.payload.question},
                                 lambda ok, **fields: {"ok": ok, **fields})
            assert queued["ok"], queued
            endpoint.publish_journal(LiveJournal(available=True, entries=committed["entries"]))
            endpoint.publish_inquiry_state(InquiryState(
                question_id=incoming.payload.question_id, status="queued"))
            endpoint.settle_request(incoming.request_id,
                LiveReply(status="queued", observed=True, state="queued"))
    finally:
        try:
            process.stdin.close()
            process.wait(timeout=5)
            join_exchanges(process)
            stopped = owned.shutdown_confirmed()
            write_fact(root / "native-collected.json", {
                "exitCode": process.returncode, "shutdownConfirmed": stopped})
        finally:
            bridge.close()
            process.stdout.close()
    return RunResult(identity=request.identity, harness=request.harness,
        end=RunEnd(status="error", reason_code="native-refused", message="model-free fixture"),
        model_responded=False, stop_evidence=StopEvidence(
            native=StopLayer(group_state="gone" if stopped else "unknown")))


class SimulatedExecutor(WorkerRunExecutor):
    def __init__(self):
        super().__init__(SimpleNamespace(name="dsh", native_resume=False,
            available=lambda: (True, None)), SimpleNamespace(check_preparation=lambda *a: None))

    def collect(self, handle, context):
        root = Path(handle.role_run_control["privateRoot"])
        native_stop = json.loads((root / "native-stopped.json").read_text(encoding="utf-8"))
        stopped = native_stop["eofObserved"] is True and handle.shutdown_confirmed() is True
        report = AdapterOutcome(status="failed", result={"modelResponded": False,
            "simulatedNativeStop": native_stop,
            "processState": {"shutdownConfirmed": stopped}}, error="model-free fixture",
            exit_code=handle.exit_code, shutdown_confirmed=stopped)
        write_fact(context.directory / "fixture-report.json", report.to_report())
        return report


def execution(startup: Path):
    from hey_my_buddy.buddy.runtime import execution as runtime
    sys.argv = [str(SELF), "--startup", str(startup)]
    executor = SimulatedExecutor()
    gate = Path(os.environ["HMB_C2_STARTUP_GATE_ROOT"]) if os.environ.get("HMB_C2_STARTUP_GATE_ROOT") else None
    register = runtime.cc.register
    credential = runtime.cc.endpoint.server_credential

    def registered(*args, **kwargs):
        result = register(*args, **kwargs)
        if gate is not None and args[0] is runtime.ExecutionLive:
            (gate / "execution-registered").touch()
            while not (gate / "namespace-locked").exists():
                time.sleep(.01)
        return result

    def server_credential():
        result = credential()
        if gate is not None:
            runtime.fsync_json(gate / "startup-credential.json", {
                "address": runtime.cc.server_address(), "credential": result.to_json()})
            if (gate / "pause-registration").exists():
                (gate / "registration-paused").touch()
                while not (gate / "namespace-release").exists():
                    time.sleep(.01)
        return result

    with patch.object(role_seam, "worker_executor", lambda name: executor), \
            patch.object(inline_run, "run_harness", simulated_run), \
            patch.object(inline_run, "CTwoLiveEndpoint", OneSlowCallEndpoint), \
            patch.object(runtime.cc, "register", side_effect=registered), \
            patch.object(runtime.cc.endpoint, "server_credential", side_effect=server_credential):
        return runtime.main()


def namespace_lock(root):
    import fcntl
    release = root / "namespace-release"
    while not (root / "execution-registered").exists():
        if release.exists():
            return
        time.sleep(.01)
    gates = list((root / "state/ipc").rglob(".gate"))
    assert len(gates) == 1, gates
    with gates[0].open("rb") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        (root / "namespace-locked").touch()
        while not release.exists():
            time.sleep(.01)


def service(root):
    from hey_my_buddy.blackboard.service.daemon import Daemon
    from hey_my_buddy.blackboard.tasks.workflow import WorkflowCoordinator
    from hey_my_buddy.buddy.harnesses.dsh.adapter import DshAdapter
    from hey_my_buddy.install.entrypoints import ENTRY_MODULES
    from hey_my_buddy.buddy.node.ledger import Attempt
    from hey_my_buddy.buddy.node.supervisor import read_marker
    from hey_my_buddy.protocol.process_identity import inspect_process_identity, process_start

    daemon = Daemon(root / "state")
    original = daemon.service

    def latest_attempt():
        with daemon.store.db.read() as db:
            row = db.execute("SELECT * FROM attempts ORDER BY created_at DESC LIMIT 1").fetchone()
        if row is None:
            return None, None
        binding = daemon.node.binding | {"taskId": row['task_id'], "attemptId": row['attempt_id'],
                                         "generation": row['generation']}
        key = Attempt.from_fact(binding)
        return row, read_marker(key.directory(daemon.node.root), key)

    def control():
        for line in sys.stdin:
            command = json.loads(line)
            if command["op"] == "status":
                row, identity = latest_attempt()
                material = read_execution_material(root)
                view = daemon.store.task_get({"runId": row['task_id']})["task"] if row else None
                bound = bool(view and daemon.live_registry.channel_for(view))
                native_ready = bool(list((root / "state").glob(
                    "harnesses/dsh/micro-tasks/*/attempts/*/run-*/fixture-request.json")))
                emit({"ok": True, "execution": material["descriptor"] if material else None,
                      "executionPid": identity["pid"] if identity else None,
                      "running": identity is not None and inspect_process_identity(identity) == "alive",
                      "bound": bound, "nativeReady": native_ready,
                      "reports": [json.loads(path.read_text(encoding="utf-8")) for path in
                                  (root / "state").glob("attempts/*/*/fixture-report.json")],
                      "errors": []})
            elif command["op"] in ("finish", "kill-execution"):
                if command["op"] == "kill-execution":
                    row, identity = latest_attempt()
                    assert row is not None and identity is not None
                    assert inspect_process_identity(identity) == 'alive'
                    assert process_start(identity['pid'], include_exited=False) == identity['startedAt']
                    os.kill(identity['pid'], signal.SIGKILL)
                else:
                    for request in (root / "state").glob("harnesses/dsh/micro-tasks/*/attempts/*/run-*/fixture-request.json"):
                        request.with_name("finish.request").touch(mode=0o600)
                emit({"ok": True})
            elif command["op"] == "submit-command":
                work = root / "command-work"
                work.mkdir()
                reply = daemon.store.task_submit({"requestId": "cancel-startup", "task": "cancel before native start",
                    "cwd": str(work), "adapter": "command", "expectedSeconds": 30,
                    "argv": [sys.executable, "-c",
                             f"from pathlib import Path; Path({str(root / 'command-started')!r}).touch()"]})
                emit({"runId": reply["task"]["runId"]})
            elif command["op"] == "stop":
                emit({"ok": True})
                return
            else:
                raise ValueError("unknown private fixture operation")

    def private_service():
        service = original()
        service.automatic_discovery = False
        enable_fixture_buddy(daemon.store, BUDDY)
        # Discovery is synthetic; service, task and live RPCs are real.
        record = {"harness": "dsh", "status": "ready", "revision": 0,
                  "command": [sys.executable], "version": "model-free-fixture", "reason": None}
        with daemon.store.db.write() as db:
            db.execute("INSERT INTO harness_health(node_id,harness,status,record_json) VALUES((SELECT node_id FROM execution_nodes WHERE is_local=1),'dsh','ready',?) "
                       "ON CONFLICT(node_id,harness) DO UPDATE SET status='ready',record_json=excluded.record_json",
                       (canonical_json(record),))
        service.harnesses.refresh = lambda name, **kwargs: service.harnesses.get(name)
        return service

    description = DshAdapter()
    description.available = lambda: (True, None)
    thread = threading.Thread(target=control, daemon=True)
    with patch.object(daemon, "service", private_service), \
         patch.dict(ENTRY_MODULES['hey_my_buddy'], {'node': 'protocol.fixtures.ctwo_controller'}), \
         patch.object(WorkflowCoordinator, "_execution_adapter", staticmethod(lambda name: description)):
        thread.start()
        daemon.run()


def node_fixture():
    """Inject the native stand-in into the real Node's spawned execution."""
    from hey_my_buddy.buddy.node import daemon, supervisor

    publish = supervisor.fsync_json

    def launch(path, value, **kwargs):
        if path.name == 'launch.json':
            argv = value['command']
            startup = argv[argv.index('--startup') + 1]
            value = value | {'command': [sys.executable, str(SELF), 'execution', '--startup', startup]}
        return publish(path, value, **kwargs)

    with patch.object(supervisor, 'fsync_json', side_effect=launch):
        daemon.main()


def main():
    if sys.argv[1:2] == ["--state-dir"]:
        return node_fixture()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("service", "execution", "native", "namespace-lock"))
    parser.add_argument("--root", type=Path)
    parser.add_argument("--startup", type=Path)
    args = parser.parse_args()
    if args.mode == "execution":
        raise SystemExit(execution(args.startup))
    if args.mode == "namespace-lock":
        namespace_lock(args.root)
        return
    globals()[args.mode](args.root)


if __name__ == "__main__":
    main()
