#!/usr/bin/env python3
"""Explicit Antigravity CLI (``agy acp``) probe: the session's answer, one turn's updates and the carrier's boundaries.

Run with ``uv run --frozen python tests/probes/antigravity_acp_probe.py [--model ID] [--effort LEVEL]``.
The probe uses the user's own login and configuration (ADR-030): ``agy`` reads only ``HOME``, and nothing
here rewrites it. Every run writes its evidence under ``tmp/antigravity-acp-probe/<timestamp>``, and every
session it opens is closed and removed with ``agy conversations clean --yes`` before the run ends. It makes
a small number of real model calls on purpose and is never part of the check suite; ``--handshake-only``
stops after ``initialize`` and ``session/new`` and makes no model call.

The steps follow the Track 0 probes note (docs/research/2026-12-02-antigravity-acp-track0-probes.md) so a
later CLI version can be compared with it: the session's own answer (selectors, available models,
subscription tier), the start-of-turn signals, the update kinds and their field names, the usage on each
``session/prompt`` response, the concurrent-prompt steering, ``session/cancel``, a cross-process
``session/resume``, and the deletion.
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

CHECKOUT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(CHECKOUT / "src"))

from hey_my_buddy.buddy.harnesses.acp import AcpClient  # noqa: E402
from hey_my_buddy.buddy.harnesses.acp.client import PermissionPolicy  # noqa: E402
from hey_my_buddy.buddy.harnesses.acp.connection import AcpRequestError  # noqa: E402
from hey_my_buddy.buddy.harnesses.antigravity import native_run  # noqa: E402
from hey_my_buddy.buddy.harnesses.antigravity.protocol import ALLOWED, MCP_SEPARATOR  # noqa: E402
from hey_my_buddy.paths import native_path  # noqa: E402

BASE = CHECKOUT / "tmp/antigravity-acp-probe"
MCP_STUB = CHECKOUT / "tests/python/buddy/harnesses/acp/mcp_stub.py"


class ProbePolicy(PermissionPolicy):
    """The probe allows one read and its own ``sleep`` commands; everything else is refused.

    The request names the tool in ``toolCall.name`` and a command in the PascalCase
    ``CommandLine`` of its raw input (Antigravity CLI 1.5.22); the human ``title`` is
    recorded and never matched.
    """

    def __init__(self, allowed_commands: tuple[str, ...]):
        super().__init__()
        self.allowed_commands = allowed_commands
        self.decisions: list[dict] = []

    def decide(self, params, *, operation: str):
        tool = params.get("toolCall") if isinstance(params, dict) else None
        name = tool.get("name") if isinstance(tool, dict) else None
        title = tool.get("title") if isinstance(tool, dict) else None
        raw = tool.get("rawInput") if isinstance(tool, dict) else None
        command = raw.get("CommandLine") if isinstance(raw, dict) else None
        option = next((item["optionId"] for item in (params.get("options") or [])
                       if isinstance(item, dict) and item.get("kind") == "allow_once"
                       and isinstance(item.get("optionId"), str)), None)
        allowed = option is not None and (
            name == "read_file" or name == f"mcp{MCP_SEPARATOR}probe{MCP_SEPARATOR}deliver_outcome"
            or name == "run_command" and command in self.allowed_commands)
        self.decisions.append({"name": name, "title": title, "command": command, "allowed": allowed})
        if allowed:
            return {"outcome": "selected", "optionId": option}, ALLOWED
        return super().decide(params, operation=operation)


class Recorder:
    """Every notification the agent sends, with its arrival time and the current prompt."""

    def __init__(self):
        self.lock = threading.Lock()
        self.frames: list[dict] = []
        self.prompt_labels: dict[int, str] = {}

    def label(self, request_id: int, text: str) -> None:
        with self.lock:
            self.prompt_labels[request_id] = text

    def observe(self, message) -> None:
        with self.lock:
            params = message.get("params") if isinstance(message, dict) else None
            update = params.get("update") if isinstance(params, dict) else None
            self.frames.append({"at": time.monotonic(), "method": message.get("method") if isinstance(message, dict) else None,
                                "update": update})

    def updates(self) -> list[dict]:
        with self.lock:
            return [frame["update"] for frame in self.frames if isinstance(frame.get("update"), dict)]


def write_json(path: Path, value: object) -> None:
    native_path(path.parent).mkdir(parents=True, exist_ok=True)
    native_path(path).write_text(json.dumps(value, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")


def shape(value):
    """A frame's field names and scalar types, with texts kept: what a fixture transcribes."""
    if isinstance(value, dict):
        return {key: shape(item) for key, item in value.items()}
    if isinstance(value, list):
        return [shape(item) for item in value[:6]]
    return value if isinstance(value, (int, float, bool)) or value is None else (
        value if isinstance(value, str) and len(value) <= 200 else f"<{len(value)} chars>")


def start(argv: list[str], root: Path, cwd: Path, policy: PermissionPolicy, recorder: Recorder) -> AcpClient:
    client = AcpClient.start(argv, private_root=root, cwd=cwd, permission_policy=policy)
    client.connection.observe(recorder.observe)
    return client


def prompt(client: AcpClient, session_id: str, text: str, *, label: str, timeout: float = 240.0) -> object:
    pending = client.start_prompt(session_id, text, timeout)
    print(f"  -> prompt {label} (id {pending.request_id})", flush=True)
    return client.await_prompt(pending)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--model", default="gemini-4-hydrogen")
    parser.add_argument("--effort", default="low")
    parser.add_argument("--command", default=shutil.which("agy") or "agy")
    parser.add_argument("--handshake-only", action="store_true",
                        help="stop after initialize and session/new: no model call")
    arguments = parser.parse_args()
    # The seam the product uses resolves the same command for the deletion at the end.
    os.environ["HMB_DEV_SOURCE"] = "1"
    os.environ["HMB_ANTIGRAVITY_CLI"] = arguments.command
    run = BASE / datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    parts = {"client-a", "client-b", "cwd", "tmp", "delete"}
    for part in parts:
        native_path(run / part).mkdir(parents=True, mode=0o700)
    (run / "cwd/probe.txt").write_text("antigravity acp probe fixture\n", encoding="utf-8", newline="\n")
    print(f"evidence: {run}")

    version = subprocess.run([arguments.command, "--version"], capture_output=True, text=True, timeout=30)
    print(f"agy --version -> {version.stdout.strip()!r} (exit {version.returncode})")

    sessions: list[str] = []
    evidence: dict = {"agyVersion": version.stdout.strip(), "steps": {}}

    def launch(name: str, policy: PermissionPolicy, recorder: Recorder) -> AcpClient:
        return start([arguments.command, "acp"], run / name, run / "cwd", policy, recorder)

    policy = ProbePolicy(("sleep 4", "sleep 30"))
    recorder = Recorder()
    client = launch("client-a", policy, recorder)
    initialize = client.initialize(timeout=60)
    print(f"initialize: {json.dumps(initialize.get('agentInfo') if isinstance(initialize, dict) else initialize)}")
    evidence["steps"]["initialize"] = shape(initialize)
    mount = [{"name": "probe", "command": sys.executable, "args": [str(MCP_STUB)]}]
    try:
        snapshot = client.new_session(str(run / "cwd"), mcp_servers=mount, timeout=60)
    except AcpRequestError as error:
        print(f"session/new refused: {error.error}")
        evidence["steps"]["session/new"] = {"error": error.error}
        shutdown = client.shutdown()
        evidence["steps"]["shutdown-a"] = shutdown
        write_json(run / "evidence.json", evidence)
        print("stopped: the CLI has no login in this HOME, so nothing else can be observed")
        return 1
    session_id = snapshot["sessionId"]
    sessions.append(session_id)
    options = snapshot.get("configOptions") or []
    available = (snapshot.get("models") or {}).get("availableModels") or []
    tier = ((snapshot.get("_meta") or {}).get("antigravity") or {}).get("tier")
    print(f"session/new: {len(options)} selectors, {len(available)} available models, tier {json.dumps(tier)}")
    print(f"  selector ids: {[option.get('id') for option in options]}")
    evidence["steps"]["session/new"] = {
        "selectorIds": [option.get("id") for option in options],
        "selectorValues": {option.get("id"): [(entry.get("value") if isinstance(entry, dict) else entry)
                                              for entry in (option.get("options") or [])] for option in options},
        "availableModelIds": [row.get("modelId") if isinstance(row, dict) else row for row in available],
        "availableModelFields": sorted({key for row in available if isinstance(row, dict) for key in row}),
        "tier": tier, "topLevelFields": sorted(snapshot), "answerKeys": sorted(snapshot)}
    def delete() -> dict:
        removed = native_run.run_delete_sessions(session_ids=sessions, cwd=str(run / "cwd"),
                                                 invocation_root=run / "delete", native_root=run / "tmp",
                                                 timeout_seconds=60, cancelled=lambda: False)
        evidence["steps"]["delete"] = removed
        print(f"delete: {removed}")
        return removed

    if arguments.handshake_only:
        client.close_session(session_id, timeout=30)
        evidence["steps"]["shutdown-a"] = client.shutdown()
        delete()
        write_json(run / "evidence.json", evidence)
        return 0

    for config_id, value in (("model", arguments.model), ("thought_level", arguments.effort)):
        echo = client.set_config_option(session_id, config_id, value, timeout=30)
        current = next((option.get("currentValue") for option in echo.get("configOptions") or []
                        if option.get("id") == config_id), None)
        print(f"set {config_id}={value}: readback {current!r}")
        evidence["steps"][f"set-{config_id}"] = {"requested": value, "readback": current}

    # One ordinary turn: the start signals, the content kinds and the usage on the response.
    recorder.label(1, "ordinary")
    response = prompt(client, session_id, "Read probe.txt with read_file, then answer with one short sentence.",
                      label="ordinary")
    ordinary = recorder.updates()
    print(f"ordinary turn: stopReason={response.get('stopReason')!r} usage={json.dumps(response.get('usage'))}")
    print(f"  first update kinds: {[update.get('sessionUpdate') for update in ordinary[:6]]}")
    kinds: dict[str, set] = {}
    for update in ordinary:
        kinds.setdefault(update.get("sessionUpdate"), set()).update(update)
    evidence["steps"]["ordinary-turn"] = {
        "stopReason": response.get("stopReason"), "usage": response.get("usage"),
        "openingKinds": [update.get("sessionUpdate") for update in ordinary[:6]],
        "updateFields": {kind: sorted(fields) for kind, fields in sorted(kinds.items(), key=lambda item: str(item[0]))},
        "frames": ordinary}

    # A concurrent prompt while a command runs: the superseded prompt ends at once.
    recorder.label(2, "steered-root")
    first = client.start_prompt(session_id, "Run `sleep 4` with run_command, then answer with one short sentence.",
                                240)
    steered = threading.Event()

    def collect_first():
        evidence["steps"]["steering"] = {"first": client.await_prompt(first)}
        steered.set()

    threading.Thread(target=collect_first, daemon=True).start()
    time.sleep(1.5)
    started = time.monotonic()
    second = prompt(client, session_id, "What is 2 + 2? Answer with the number only.", label="steering")
    first_latency = steered.wait(timeout=30)
    evidence["steps"]["steering"].update({
        "steering": second, "firstEndedWithinSeconds": round(time.monotonic() - started, 3) if first_latency else None,
        "permissionDecisions": policy.decisions})
    print(f"steering: first ended within {evidence['steps']['steering']['firstEndedWithinSeconds']}s, "
          f"steering stopReason={second.get('stopReason')!r} usage={json.dumps(second.get('usage'))}")

    # Cancel a long command, then resume the session in a new process.
    recorder.label(3, "cancelled")
    third = client.start_prompt(session_id, "Run `sleep 30` with run_command, then answer with one short sentence.", 240)
    time.sleep(2.0)
    client.cancel(session_id, timeout=10)
    try:
        cancelled = client.await_prompt(third)
    except Exception as error:  # noqa: BLE001 - the probe records whatever the agent answered
        cancelled = {"error": f"{type(error).__name__}: {error}"}
    evidence["steps"]["cancel"] = {"response": cancelled, "updates": recorder.updates()}
    print(f"cancel: {json.dumps(cancelled.get('stopReason') if isinstance(cancelled, dict) else cancelled)}")
    client.close_session(session_id, timeout=30)
    evidence["steps"]["shutdown-a"] = client.shutdown()

    recorder_b = Recorder()
    client_b = launch("client-b", ProbePolicy(()), recorder_b)
    client_b.initialize(timeout=60)
    resumed = client_b.resume_session(session_id, str(run / "cwd"), mcp_servers=mount, timeout=60)
    evidence["steps"]["resume"] = {"answerKeys": sorted(resumed), "answerCarriesSessionId": "sessionId" in resumed,
                                   "replayedBeforeAnswer": len(recorder_b.updates())}
    print(f"resume: answer keys {sorted(resumed)}, {len(recorder_b.updates())} notifications before the answer")
    final = prompt(client_b, session_id, "Which command did I cancel in this session? Answer with the command only.",
                   label="after-resume")
    evidence["steps"]["after-resume"] = {"response": final, "updates": recorder_b.updates()}
    print(f"after resume: stopReason={final.get('stopReason')!r} usage={json.dumps(final.get('usage'))}")
    client_b.close_session(session_id, timeout=30)
    evidence["steps"]["shutdown-b"] = client_b.shutdown()

    delete()
    write_json(run / "evidence.json", evidence)
    print(f"evidence written: {run / 'evidence.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
