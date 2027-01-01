"""Adapter contract: how one attempt becomes real external work.

Adapters never receive database handles and never write authoritative state. They
receive an execution context, own the child process handle, and return a
structured result the execution process submits through C-Two.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from ...errors import BoardError
from ...paths import resolved_path
from ...protocol.remote_redaction import RemotePathRedactor
from ...protocol.turn_input import MANAGED_TURN_INPUT_VERSION
from ...protocol.process_identity import COMMAND_STOP_GRACE_SECONDS
from ...protocol.process_handle import ProcessHandle, open_logs


@dataclass
class ExecutionContext:
    """Everything an adapter may know about one attempt."""

    task_id: str
    attempt_id: str
    generation: int
    spec: dict
    directory: Path
    runtime: dict
    environment: dict
    #: Bounded decision payload the service persisted for this attempt, handed to the
    #: worker in its claim and written to disk by the decision adapter. It is the only
    #: way decision input reaches a model; adapters still never see the database.
    decision_input: dict | None = None
    #: MicroTask turn claim: the service-owned turn identity plus the bounded context.
    #: Coding adapters write it to the private attempt directory and pass the
    #: runner its absolute path; internal executions can have no micro task turn.
    turn: dict | None = None
    #: Attempt-scoped credential handed to the coding child. It is written to a private
    #: file (never into the model-visible turn input) and exported by path.
    agent_credential: str | None = None
    session_record_path: str | None = None
    #: Execution-local supervision, never serialized or passed to a harness.
    model_response_wait: Any = None
    accepted_stop: Any = None
    node_workspace: dict | None = None
    remote: bool = False
    redactor: RemotePathRedactor | None = None
    effective_workspace: dict | None = field(default=None, init=False)

    @property
    def cwd(self) -> str:
        """The Worker workspace path, or the directory of a non-Worker execution."""
        turn_input = self.turn_input
        if turn_input is not None and turn_input["version"] != MANAGED_TURN_INPUT_VERSION:
            from ...protocol.workspace_manifest import turn_manifest
            if self.effective_workspace is None:
                self.effective_workspace = turn_manifest(Path(self.environment["HMB_STATE_DIR"]), turn_input, node_workspace=self.node_workspace)
            return self.effective_workspace["path"]
        return self.spec["cwd"]

    @property
    def turn_input(self) -> dict | None:
        return self.turn["input"] if self.turn is not None else None

    @property
    def turn_id(self) -> str | None:
        return self.turn["turnId"] if self.turn is not None else None

    @property
    def prior_sessions(self) -> list[dict]:
        """The service-frozen allowlist for historical session reads."""
        return list(self.turn.get("priorSessions") or ()) if self.turn is not None else []

    def task_file(self) -> Path:
        return self.directory / "task.txt"

    def turn_input_file(self) -> Path:
        return self.directory / "turn-input.json"

    def turn_output_file(self) -> Path:
        return self.directory / "turn-output.json"

    def credential_file(self) -> Path:
        from ...private_dirs import context_root
        return context_root(self) / "agent-credential.json"

    def wire_path(self, path: Path) -> str:
        if self.remote:
            state_dir = Path(self.environment["HMB_STATE_DIR"])
            return PurePosixPath("board", *path.relative_to(state_dir).parts).as_posix()
        return str(resolved_path(path))

    def log_paths(self) -> dict:
        return {
            "stdout": str(self.directory / "runner.stdout.log"),
            "stderr": str(self.directory / "runner.stderr.log"),
        }


@dataclass
class AdapterOutcome:
    """One structured attempt outcome, exactly as the worker reports it."""

    status: str  # ok | failed | cancelled
    result: dict = field(default_factory=dict)
    error: str | None = None
    exit_code: int | None = None
    signal: str | None = None
    shutdown_confirmed: bool = False
    artifacts: list[dict] = field(default_factory=list)

    def to_report(self) -> dict:
        return {
            "status": self.status,
            "result": self.result,
            "error": self.error,
            "exitCode": self.exit_code,
            "signal": self.signal,
            "shutdownConfirmed": self.shutdown_confirmed,
            "artifacts": self.artifacts,
        }


@dataclass(frozen=True)
class ReadOnlyStructuredRequest:
    """Generic native read-only call; no workflow turn or agent authority."""

    cwd: str
    prompt: str
    output_schema: dict | None = None
    capture_evidence: bool = False


@dataclass(frozen=True)
class NoToolStructuredRequest:
    """One tool-free native call in a Host-created empty private directory."""

    cwd: str
    prompt: str
    output_schema: dict | None = None
    capture_evidence: bool = False


@dataclass(frozen=True)
class BoundSessionServices:
    """Process-free native binding; the role owns the prompt and business rules.

    Only the description and actual tool names are public values. ``services``
    stays opaque in the controller process and never enters a run frame.
    """

    description: Any
    completion_tool: str
    checkpoint_tool: str | None
    answer_tool: str | None
    services: object
    prior_session_tools: tuple[str, ...] = ()


class Adapter:
    """Base class for the built-in adapters."""

    name = "base"
    capabilities: tuple[str, ...] = ()
    native_resume = False
    interrupted_resume = False
    native_resume_permission_change = False
    #: Whether an executed format correction keeps the native session context
    #: (ADR-035 decision 8). A preserving driver receives only the precise
    #: error locations as its correction input; every other driver starts a
    #: fresh native session and receives the full reassembled input.
    same_session_corrections = False
    model_discovery = False
    def discover_models(self, *, state_dir: Path) -> dict:
        raise BoardError("CATALOG_UNAVAILABLE", f"{self.name} does not declare model discovery")

    def delete_sessions(self, session_ids: list[str], *, state_dir: Path) -> dict[str, str]:
        raise BoardError("UNSUPPORTED", f"{self.name} does not declare session deletion")

    def discovery_available(self) -> tuple[bool, str | None]:
        """Whether fresh metadata can be queried; execution readiness may be stricter."""
        return self.available()

    @staticmethod
    def validate_turn_provenance(record: dict) -> str | None:
        return "this adapter does not support micro task turn provenance"

    def available(self) -> tuple[bool, str | None]:
        return True, None

    def prepare(self, context: ExecutionContext) -> None:  # pragma: no cover - trivial
        """Validate that this adapter can run the context; raise BoardError otherwise."""

    def start(self, context: ExecutionContext) -> "ProcessHandle":
        raise NotImplementedError

    def collect(self, handle: "ProcessHandle", context: ExecutionContext) -> AdapterOutcome:
        raise NotImplementedError

    def stop(self, handle: "ProcessHandle", *, stop_initiator: str,
             grace_deadline: float | None) -> None:
        """Stop work using this executor's own cancellation policy."""
        handle.force_stop_requested = True
        self.cancel(handle)

    def cancel(self, handle: "ProcessHandle", *, grace_seconds: float = COMMAND_STOP_GRACE_SECONDS) -> None:
        handle.terminate(grace_seconds=grace_seconds)


def unsupported(adapter: str, reason: str) -> BoardError:
    return BoardError("UNSUPPORTED_ADAPTER", reason, adapter=adapter)
