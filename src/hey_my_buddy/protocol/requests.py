"""Pydantic requests for the supported CLI and its matching service operations.

The models describe caller input. The service authenticates and removes
transport credentials before parsing a request, then derives creation identity.
"""
from __future__ import annotations

import os
from pathlib import PurePosixPath
import re
from typing import Annotated, ClassVar, Literal
import unicodedata

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationError, model_validator

from ..errors import BoardError
from ..paths import is_absolute_path
from .checkout import uses_git_checkout
from .harness_names import HARNESS_NAMES

MAX_TEXT_BYTES = 1024 * 1024
MAX_NOTE_BYTES = 10000
IDENTIFIER = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
SHA256 = re.compile(r"^[0-9a-f]{64}$")


def _nonempty(value: str) -> str:
    if not value.strip() or "\0" in value:
        raise ValueError("must be nonempty and contain no NUL")
    return value


def _bounded(value: str, maximum: int) -> str:
    _nonempty(value)
    if len(value.encode("utf-8")) > maximum:
        raise ValueError(f"must be at most {maximum} UTF-8 bytes")
    return value


def _title(value: str) -> str:
    _nonempty(value)
    return " ".join(value.split())


def _identifier(value: str) -> str:
    if not IDENTIFIER.fullmatch(value):
        raise ValueError("must be an identifier of 1-128 letters, digits, '.', '_', ':' or '-'")
    return value


def _sha256(value: str) -> str:
    if not SHA256.fullmatch(value):
        raise ValueError("must be a lowercase SHA-256 digest")
    return value


def _cwd(value: str) -> str:
    if not is_absolute_path(value) or "\0" in value:
        raise ValueError("must be an absolute directory path")
    return value


def _absolute_path(value: str) -> str:
    if not is_absolute_path(value) or "\0" in value:
        raise ValueError("must be an absolute path")
    return value


def _relative_path(value: str) -> str:
    if not value or "\0" in value or (os.name == "nt" and ("\\" in value or ":" in value)):
        raise ValueError("must be a relative checkout path")
    path = PurePosixPath(value)
    if path.is_absolute() or any(part == ".." or part.lower() == ".git" for part in path.parts):
        raise ValueError("must stay inside the checkout and exclude .git")
    return value


def _buddy(value: str) -> str:
    _nonempty(value)
    return value


def _execution_target(value: str) -> str:
    target = _nonempty(value).strip()
    if target.casefold() == "any":
        raise ValueError("executionTarget must name one execution node")
    return target


NAMED_BUDDY_DESCRIPTION = ("a buddy's alias (case-insensitive) or complete name"
                           " 'nodeAlias / harness / provider / model / effort', optionally followed by ' [alias]';"
                           " both parts must identify the same buddy")
ROLE_CONTINUE_BUDDY_DESCRIPTION = f"'route' or {NAMED_BUDDY_DESCRIPTION}"
BUDDY_NAME_DESCRIPTION = f"{ROLE_CONTINUE_BUDDY_DESCRIPTION}; `get` with buddies reads enabled names"

Title = Annotated[str, Field(min_length=1, max_length=200, description="Nonempty title, at most 200 characters"), AfterValidator(_title)]
Text = Annotated[str, Field(json_schema_extra={"x-maxUtf8Bytes": MAX_TEXT_BYTES}),
                 AfterValidator(lambda value: _bounded(value, MAX_TEXT_BYTES))]
Note = Annotated[str, Field(json_schema_extra={"x-maxUtf8Bytes": MAX_NOTE_BYTES}),
                 AfterValidator(lambda value: _bounded(value, MAX_NOTE_BYTES))]
RunId = Annotated[str, AfterValidator(_identifier)]
Digest = Annotated[str, AfterValidator(_sha256)]
Cwd = Annotated[str, AfterValidator(_cwd)]
NodeId = Annotated[str, Field(pattern=r"^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}$")]
AbsolutePath = Annotated[str, AfterValidator(_absolute_path)]
RelativePath = Annotated[str, AfterValidator(_relative_path)]
BuddyName = Annotated[str, AfterValidator(_buddy)]
Access = Literal["read", "write", "full"]
Checkout = Literal["existing", "worktree", "none", "scratch", "macro"]
Harness = Literal[*HARNESS_NAMES]
ExpectedSeconds = Annotated[int, Field(strict=True, ge=1, le=86400)]
Paths = Annotated[list[RelativePath], Field(max_length=256)]


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    rules: ClassVar[tuple[str, ...]] = ()
    nullable_fields: ClassVar[frozenset[str]] = frozenset()

    @model_validator(mode="before")
    @classmethod
    def _reject_explicit_null(cls, value):
        if isinstance(value, dict):
            for name in value:
                if name in cls.model_fields and value[name] is None and name not in cls.nullable_fields:
                    raise ValueError(f"{name} must be omitted when inapplicable; null is not a value")
        return value


class EmptyRequest(Request):
    """No parameters."""


class AutostartRequest(Request):
    """Inspect or change this installation's login registration."""
    action: Literal["status", "enable", "disable"] = "status"


class C4InstallRequest(Request):
    """Inspect or install the compatible c4 binary on this machine."""
    action: Literal["status", "install"] = "install"
    baseUrl: str | None = None
    fromFile: str | None = None
    force: bool = False

    @model_validator(mode="after")
    def _options(self):
        if self.action == "status" and self.model_fields_set - {"action"}:
            raise ValueError("status takes no install options")
        if self.baseUrl is not None and self.fromFile is not None:
            raise ValueError("baseUrl and fromFile cannot be combined")
        for value in (self.baseUrl, self.fromFile):
            if value is not None:
                _nonempty(value)
        return self


class BridgeRequest(Request):
    """Manage the local c4 bridge without a running board."""
    action: Literal["start", "status", "stop", "rotate-token"] = "status"
    publicHost: str | None = None
    bind: str = "0.0.0.0:9443"
    quicBind: str = "0.0.0.0:9444"
    label: str | None = None
    c4Path: str | None = None
    foreground: bool = False

    @model_validator(mode="after")
    def _options(self):
        if self.action == "start" and self.publicHost is None:
            raise ValueError("publicHost is required for start")
        if self.action != "start" and self.model_fields_set - {"action"}:
            raise ValueError("bridge options apply only to start")
        return self


class OutputRequest(Request):
    """CLI-only output projection."""
    output: Literal["brief", "full"] = "brief"


class CreateRequest(Request):
    """Create a macro task in the project containing cwd."""
    cwd: Cwd = Field(description="Absolute project directory; availability is checked when used")
    title: Title
    goal: Text = Field(description="Nonempty goal, at most 1 MiB UTF-8")


class AmendRequest(Request):
    """Append a macro task goal revision, or return the current identical goal."""
    macroTaskId: RunId
    goal: Text = Field(description="Nonempty goal, at most 1 MiB UTF-8")


class _Submission(Request):
    cwd: Cwd = Field(description="Absolute project directory on the Blackboard")
    title: Title
    task: Text = Field(description="Nonempty task, at most 1 MiB UTF-8")
    buddy: BuddyName
    executionTarget: Annotated[str, AfterValidator(_execution_target)] = "local"
    checkout: Checkout
    access: Access
    expectedSeconds: ExpectedSeconds
    inputs: Paths | None = Field(default=None, description="Explicit untracked inputs; required for Git checkouts, may be []")
    writeScope: Paths | None = Field(default=None, description="Nonempty authorized relative paths; ['.'] means entire checkout")
    accessNote: Note | None = Field(default=None, description="Required single-line reason for full access")
    fixes: RunId | None = None
    rules: ClassVar[tuple[str, ...]] = (
        "checkout worktree/existing requires inputs, including an explicit [] when none; checkout none forbids inputs and writeScope, as do scratch and macro",
        "access read forbids writeScope; write/full on a Git checkout requires a nonempty writeScope",
        "access full requires a single-line accessNote; read/write forbid accessNote",
    )

    @model_validator(mode="after")
    def _combinations(self):
        supplied = self.model_fields_set
        git = uses_git_checkout(self.checkout)
        if git and ("inputs" not in supplied or self.inputs is None):
            raise ValueError("inputs is required for worktree/existing, and may be []")
        if not git and ("inputs" in supplied or "writeScope" in supplied):
            raise ValueError("inputs and writeScope are inapplicable without a Git checkout")
        if self.access == "read" and "writeScope" in supplied:
            raise ValueError("writeScope is inapplicable with access read")
        if git and self.access in ("write", "full") and not self.writeScope:
            raise ValueError("writeScope must be a nonempty list for write/full Git checkout")
        if self.access == "full":
            if self.accessNote is None or self.accessNote.splitlines() != [self.accessNote]:
                raise ValueError("accessNote must be a nonempty single-line reason for full access")
        elif "accessNote" in supplied:
            raise ValueError("accessNote is only applicable with access full")
        return self


class SubmitRequest(_Submission):
    """Submit a Host micro task under one macro task or as standalone."""
    macroTaskId: RunId | Literal["standalone"] = Field(description="Existing macro task id or explicit 'standalone'")
    buddy: BuddyName = Field(description=BUDDY_NAME_DESCRIPTION)
    delegationAuthority: Literal[True] | None = Field(default=None, description="Only when explicitly authorized; requires full access and a named buddy")
    rules: ClassVar[tuple[str, ...]] = _Submission.rules + (
        "delegationAuthority=true requires access full and a complete named buddy",
    )

    @model_validator(mode="after")
    def _delegation(self):
        if "delegationAuthority" in self.model_fields_set:
            if self.delegationAuthority is not True or self.access != "full" or self.buddy == "route":
                raise ValueError("delegationAuthority=true requires full access and a complete named buddy")
        return self


class LeadSubmitRequest(_Submission):
    """Lead-owned submission; macro task and owner come from the credential."""

    buddy: BuddyName = Field(description=NAMED_BUDDY_DESCRIPTION)

    @model_validator(mode="after")
    def _explicit_buddy(self):
        if self.buddy == "route":
            raise ValueError("Lead submission requires a complete named buddy")
        return self


class AwaitRequest(Request):
    """Observe one existing micro task until a boundary, delivery, reminder, new issue or window end."""
    runId: RunId
    waitSeconds: Annotated[int, Field(strict=True, ge=1, le=86400)] = 86400


class RoutingHistoryRequest(Request):
    """Bounded routing history page for one run."""
    limit: Annotated[int, Field(strict=True, ge=1, le=100)] | None = None
    before: Annotated[int, Field(strict=True, ge=1, le=2**63 - 1)] | None = None


class GetRequest(Request):
    """Read one run, macro task, project or the enabled buddies."""
    runId: RunId | None = None
    macroTaskId: RunId | None = None
    cwd: Cwd | None = None
    buddies: Literal[True] | None = Field(default=None, description="Read the enabled buddies; true is the only value")
    limit: Annotated[int, Field(strict=True, ge=1, le=100)] | None = None
    before: Annotated[str, Field(min_length=1, max_length=512), AfterValidator(_nonempty)] | None = None
    includeAudit: bool | None = None
    routingHistory: RoutingHistoryRequest | None = None
    rules: ClassVar[tuple[str, ...]] = (
        "exactly one of runId, macroTaskId, cwd, buddies is required",
        "buddies accepts only true and lists every enabled buddy by its complete name and current alias with whether it can take work now",
        "includeAudit and routingHistory apply only to a run; limit and before apply only to a collection",
    )

    @model_validator(mode="after")
    def _selector(self):
        supplied = self.model_fields_set
        if sum(name in supplied for name in ("runId", "macroTaskId", "cwd", "buddies")) != 1:
            raise ValueError("exactly one of runId, macroTaskId, cwd or buddies is required")
        if "runId" in supplied and any(name in supplied for name in ("limit", "before")):
            raise ValueError("limit and before apply only to a collection")
        if "runId" not in supplied and any(name in supplied for name in ("includeAudit", "routingHistory")):
            raise ValueError("includeAudit and routingHistory apply only to runId")
        return self


class GetWireRequest(GetRequest):
    """Service read with an optional reminder for the blocking await boundary."""
    includeUnsettled: Literal[True] | None = None

    @model_validator(mode="after")
    def _unsettled_run(self):
        if "includeUnsettled" in self.model_fields_set and self.runId is None:
            raise ValueError("includeUnsettled applies only to runId")
        return self


class RoleGetRequest(Request):
    """Read only the credential's own run, or a Lead-owned run named by runId."""
    runId: RunId | None = None
    includeAudit: bool | None = None
    routingHistory: RoutingHistoryRequest | None = None


class InquireRequest(Request):
    """Observe, ask or read an existing inquiry on a micro task."""
    runId: RunId
    question: Annotated[str, Field(json_schema_extra={"x-maxUtf8Bytes": 4000}),
                        AfterValidator(lambda value: _bounded(value, 4000))] | None = None
    inquiryId: RunId | None = None
    timeoutMs: Annotated[int, Field(strict=True, ge=100, le=5000)] | None = None
    waitMs: Annotated[int, Field(strict=True, ge=0, le=30000)] | None = None
    rules: ClassVar[tuple[str, ...]] = ("question and inquiryId cannot be combined; omit both to observe",)

    @model_validator(mode="after")
    def _selection(self):
        if "question" in self.model_fields_set and "inquiryId" in self.model_fields_set:
            raise ValueError("question and inquiryId cannot be combined")
        return self


class ContinueRequest(Request):
    """Answer a boundary or continue from an exact artifact or turn."""
    runId: RunId
    requestId: RunId | None = None
    artifactId: RunId | None = None
    turnId: RunId | None = None
    input: Text | None = None
    buddy: BuddyName | None = Field(default=None, description=BUDDY_NAME_DESCRIPTION)
    access: Access | None = None
    writeScope: Paths | None = None
    accessNote: Note | None = None
    resolution: Literal["restore", "adopt", "abandon"] | None = None
    observedFingerprint: Digest | None = None
    paths: Paths | None = None
    note: Note | None = None
    rules: ClassVar[tuple[str, ...]] = (
        "exactly one of requestId, artifactId or turnId identifies the answered fact",
        "artifactId/turnId continuation requires input; requestId requires input, resolution, or both",
        "resolution requires requestId and observedFingerprint; adopt/abandon require note and forbid paths",
        "access or writeScope changes require input; access read forbids writeScope; access full requires accessNote",
    )

    @model_validator(mode="after")
    def _combination(self):
        supplied = self.model_fields_set
        if sum(name in supplied for name in ("requestId", "artifactId", "turnId")) != 1:
            raise ValueError("exactly one of requestId, artifactId or turnId is required")
        if ("artifactId" in supplied or "turnId" in supplied) and self.input is None:
            raise ValueError("input is required to continue an artifact or turn")
        if "requestId" in supplied and self.resolution is None and self.input is None:
            raise ValueError("requestId continuation requires resolution or input")
        if self.resolution is not None:
            if "requestId" not in supplied or self.observedFingerprint is None:
                raise ValueError("resolution requires requestId and observedFingerprint")
            if self.resolution in ("adopt", "abandon") and (self.note is None or "paths" in supplied):
                raise ValueError("adopt/abandon require note and forbid paths")
        elif any(key in supplied for key in ("observedFingerprint", "paths")):
            raise ValueError("observedFingerprint and paths require resolution")
        if self.input is None and "buddy" in supplied:
            raise ValueError("buddy requires continuation input")
        if any(key in supplied for key in ("access", "writeScope", "accessNote")) and self.input is None:
            raise ValueError("access or writeScope changes require input")
        if self.access == "read" and "writeScope" in supplied:
            raise ValueError("writeScope is inapplicable with access read")
        if self.access == "full":
            if self.accessNote is None or self.accessNote.splitlines() != [self.accessNote]:
                raise ValueError("access full requires a single-line accessNote")
        elif "accessNote" in supplied:
            raise ValueError("accessNote applies only to access full")
        if "writeScope" in supplied and not self.writeScope:
            raise ValueError("writeScope must be a nonempty list")
        return self


class IntegrationTarget(Request):
    path: AbsolutePath
    ref: Annotated[str, Field(min_length=1, max_length=512), AfterValidator(_nonempty)]


class RoleContinueRequest(ContinueRequest):
    """Lead-owned continuation; buddy directory queries belong to Hosts."""

    buddy: BuddyName | None = Field(default=None, description=ROLE_CONTINUE_BUDDY_DESCRIPTION)


class AcceptRequest(Request):
    """Accept an exact delivered artifact against one explicit integration decision."""
    runId: RunId
    artifactId: RunId
    note: Note
    target: IntegrationTarget | None = None
    notRequired: Note | None = None
    adjusted: bool | None = None
    hostPaths: Paths | None = None
    beforeCommit: RunId | None = None
    rules: ClassVar[tuple[str, ...]] = (
        "exactly one of target {path,ref} or nonempty notRequired is required",
        "notRequired forbids adjusted, hostPaths and beforeCommit",
        "target requires beforeCommit unless its tip merge proves the previous target from its parents",
        "checkout none can only use notRequired; the service checks the stored checkout",
    )

    @model_validator(mode="after")
    def _integration(self):
        supplied = self.model_fields_set
        if ("target" in supplied) == ("notRequired" in supplied):
            raise ValueError("exactly one of target or notRequired is required")
        if "notRequired" in supplied and any(key in supplied for key in ("adjusted", "hostPaths", "beforeCommit")):
            raise ValueError("notRequired forbids adjusted, hostPaths and beforeCommit")
        return self


class InterruptRequest(Request):
    """Request a stop for active work and its owned work without waiting."""
    rules: ClassVar[tuple[str, ...]] = ("interrupt applies while work is active or shutdown remains unconfirmed",)
    runId: RunId
    note: Note | None = None


class CancelRequest(Request):
    """Close a stopped micro task and preserve its partial output."""
    rules: ClassVar[tuple[str, ...]] = (
        "the micro task and its owned work must already be stopped",
        "artifactId is required for a delivered result and otherwise may identify the current stopped turn's fixed result",
    )
    runId: RunId
    artifactId: RunId | None = None
    note: Note


class SuggestRequest(Request):
    """Worker or Lead suggestion on its credential-bound run."""
    runId: RunId | None = None
    body: Annotated[str, Field(json_schema_extra={"x-maxUtf8Bytes": 4000}),
                    AfterValidator(lambda value: _bounded(value, 4000))]


class LeadListRequest(Request):
    """Credential-scoped page of Lead-owned tasks."""
    limit: Annotated[int, Field(strict=True, ge=1, le=100)] | None = None
    before: Annotated[str, Field(min_length=1, max_length=512), AfterValidator(_nonempty)] | None = None


class HarnessesRequest(Request):
    """Read current harness availability and capabilities."""
    nodeId: NodeId | None = None
    includeUnavailable: bool | None = None
    refresh: bool | None = None
    harness: Harness | None = None


class HarnessSetRequest(Request):
    """Select one harness executable, or null to restore automatic detection."""
    harness: Harness
    nodeId: NodeId | None = None
    path: Annotated[str, Field(min_length=1, max_length=4096)] | None = Field(
        description="Absolute executable path on the selected node, or null for automatic detection")
    nullable_fields: ClassVar[frozenset[str]] = frozenset({"path"})


GroupName = Annotated[str, AfterValidator(lambda value: _bounded(value, 256).strip())]
ConcurrencyLimit = Annotated[int, Field(ge=1, le=2**63 - 1)]
ServiceName = Annotated[str, AfterValidator(lambda value: _bounded(value, 256))]


class CoolingClearRequest(Request):
    """Clear the deadline for a cooling group or matching model services."""
    rules = ("Either groupId alone, or harness and provider with optional model and nodeId.",)
    requestId: RunId
    harness: Harness | None = None
    provider: ServiceName | None = None
    model: ServiceName | None = None
    groupId: RunId | None = None
    nodeId: RunId | None = None

    @model_validator(mode="after")
    def _selector(self):
        if self.groupId is not None:
            if self.model_fields_set & {"harness", "provider", "model", "nodeId"}:
                raise ValueError("groupId cannot be combined with harness, provider, model or nodeId")
        elif self.harness is None or self.provider is None:
            raise ValueError("harness and provider are required when groupId is omitted")
        return self


class ModelServiceMember(Request):
    nodeId: RunId
    harness: Harness
    provider: ServiceName
    model: ServiceName


GroupMembers = Annotated[list[ModelServiceMember], Field(min_length=1, max_length=2000)]


class CoolingGroupCreateRequest(Request):
    requestId: RunId
    name: GroupName
    members: GroupMembers | None = None


class ConcurrencyGroupCreateRequest(CoolingGroupCreateRequest):
    concurrencyLimit: ConcurrencyLimit | None = None
    nullable_fields: ClassVar[frozenset[str]] = frozenset({"concurrencyLimit"})


class GroupRequest(Request):
    requestId: RunId
    groupId: RunId


class ConcurrencyGroupDeleteRequest(GroupRequest):
    pass


class ConcurrencyGroupUpdateRequest(GroupRequest):
    name: GroupName | None = None
    concurrencyLimit: ConcurrencyLimit | None = None
    nullable_fields: ClassVar[frozenset[str]] = frozenset({"concurrencyLimit"})

    @model_validator(mode="after")
    def _patch(self):
        if not self.model_fields_set & {"name", "concurrencyLimit"}:
            raise ValueError("name or concurrencyLimit is required")
        return self


class ConcurrencyGroupAssignRequest(GroupRequest):
    members: GroupMembers


class CoolingGroupDeleteRequest(GroupRequest):
    pass


class CoolingGroupUpdateRequest(GroupRequest):
    name: GroupName


class CoolingGroupAssignRequest(Request):
    requestId: RunId
    groupId: RunId | None
    members: GroupMembers
    nullable_fields: ClassVar[frozenset[str]] = frozenset({"groupId"})


GROUP_WIRE_REQUESTS = {
    "concurrency_group_create": ConcurrencyGroupCreateRequest,
    "concurrency_group_update": ConcurrencyGroupUpdateRequest,
    "concurrency_group_assign": ConcurrencyGroupAssignRequest,
    "concurrency_group_delete": ConcurrencyGroupDeleteRequest,
    "cooling_group_create": CoolingGroupCreateRequest,
    "cooling_group_update": CoolingGroupUpdateRequest,
    "cooling_group_assign": CoolingGroupAssignRequest,
    "cooling_group_delete": CoolingGroupDeleteRequest,
}


class RuntimeRequest(Request):
    """Inspect installed runtime identity and source leakage."""
    destination: AbsolutePath | None = None


class NodeWorkspaceRootRequest(Request):
    """Read, set, or restore the local execution node's workspace root."""
    path: AbsolutePath | None = Field(
        default=None, description="Set an absolute root, pass null to restore the default, or omit to inspect."
    )
    nullable_fields: ClassVar[frozenset[str]] = frozenset({"path"})


class StoragePlanRequest(Request):
    """Preview storage reclamation, optionally for a macro task and node."""
    macroTaskId: RunId | None = None
    nodeId: NodeId | None = None

    @model_validator(mode="after")
    def require_macro_for_node(self):
        if self.nodeId is not None and self.macroTaskId is None:
            raise ValueError("nodeId requires macroTaskId")
        return self


class StorageApplyRequest(Request):
    """Apply the named storage plan after explicit confirmation."""
    planId: Annotated[str, Field(pattern=r"^stg-[0-9a-f]{32}$")]
    commandId: RunId
    confirm: Literal[True]


class ServiceControlRequest(Request):
    """Stop or restart the service while preserving truthful shutdown evidence."""
    drainSeconds: Annotated[int, Field(strict=True, ge=0, le=120)] | None = None
    note: Note | None = None


class ServiceControlWireRequest(ServiceControlRequest):
    action: Literal["stop", "restart", "status"]


class ConsoleRequest(Request):
    """Open, observe or close the browser console."""
    action: Literal["open", "status", "close"] = "open"
    browser: bool | None = Field(default=None, description="Local open choice; default true")
    wait: bool | None = Field(default=None, description="Local open choice; default false")
    expectedConsoleId: Annotated[str, Field(pattern=r"^[0-9a-f]{24}$")] | None = None
    rules: ClassVar[tuple[str, ...]] = (
        "browser and wait apply only to open; expectedConsoleId applies only to close",
    )

    @model_validator(mode="after")
    def _action(self):
        supplied = self.model_fields_set
        if self.action != "open" and ("browser" in supplied or "wait" in supplied):
            raise ValueError("browser and wait apply only to console open")
        if self.action != "close" and "expectedConsoleId" in supplied:
            raise ValueError("expectedConsoleId applies only to console close")
        return self


class ConsoleWireRequest(Request):
    """Console lifecycle fields that cross the service boundary."""
    action: Literal["open", "status", "close"] = "open"
    expectedConsoleId: Annotated[str, Field(pattern=r"^[0-9a-f]{24}$")] | None = None

    @model_validator(mode="after")
    def _action(self):
        if self.action != "close" and "expectedConsoleId" in self.model_fields_set:
            raise ValueError("expectedConsoleId applies only to console close")
        return self


class RelocateRequest(Request):
    """Record a marked Git project's new location without stopping or reclaiming work."""
    cwd: Cwd = Field(description="Directory in the moved Git project; its existing marker identifies it")


NodeToken = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
RelayId = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,128}$")]
NetworkText = Annotated[str, AfterValidator(lambda value: _bounded(value, 4096))]


class RelayNetwork(Request):
    """Configuration for the private local c4 relay."""
    nullable_fields = frozenset({"clusterSecret"})
    label: Annotated[str, AfterValidator(lambda value: _bounded(value, 128))] | None = None
    c4Path: NetworkText | None = None
    bindPort: Annotated[int, Field(ge=1, le=65535)] | None = None
    bridge: NetworkText | None = None
    bridgeToken: NetworkText | None = None
    clusterSecret: NetworkText | None = None
    seeds: Annotated[list[NetworkText], Field(max_length=64)] = Field(default_factory=list)
    advertiseUrl: NetworkText | None = None
    edgeBind: NetworkText | None = None
    memoryBudgetBytes: Annotated[int, Field(ge=0)] | None = None
    fileSpillBudgetBytes: Annotated[int, Field(ge=0)] | None = None

    @model_validator(mode="after")
    def _mesh(self):
        if self.bridge is None and self.bridgeToken is not None:
            raise ValueError("bridgeToken requires bridge")
        if self.bridge is not None or self.label is not None:
            from .mesh_link import validate_bridge
            validate_bridge({'v': 1, 'bridge': self.bridge or 'https://example.invalid',
                             'bridgeToken': self.bridgeToken or 'unconfigured',
                             **({'label': self.label} if self.label is not None else {})})
        if self.clusterSecret is not None and re.fullmatch(r'[0-9a-f]{64}', self.clusterSecret) is None:
            raise ValueError('clusterSecret must be 32 bytes encoded as lowercase hex')
        if any(re.fullmatch(r'iroh://[0-9a-f]{32,128}', seed) is None for seed in self.seeds):
            raise ValueError('seeds must be iroh endpoint URLs')
        return self


class NodeSelectionRequest(Request):
    """Identify an execution node by its immutable UUID."""
    nodeId: NodeId


class NodePairRequest(NodeSelectionRequest):
    """Pair with an execution node or update its credential."""
    nullable_fields = frozenset({"nodeAlias"})
    nodeName: NetworkText
    nodeAlias: str | None = None
    relayRoute: RelayId
    token: NodeToken
    ledgerId: NodeId | None = None
    boardId: NodeId | None = None
    peerBoardId: NodeId | None = None
    bridgeId: NodeId | None = None
    accountScope: Literal["shared", "separate"] = "shared"

    @model_validator(mode="after")
    def _route(self):
        if self.relayRoute != f"hmb-node-{self.nodeId}":
            raise ValueError("relayRoute must match nodeId")
        return self


class NodePairWireRequest(NodePairRequest):
    token: NodeToken = Field(validation_alias="nodeToken")


class NodeRenameRequest(NodeSelectionRequest):
    """Set or clear an execution node's alias in the Board's directory."""
    nullable_fields = frozenset({"nodeAlias"})
    nodeAlias: str | None


class NodeAccountScopeRequest(NodeSelectionRequest):
    """Preview or switch one execution node's account scope and split groups."""
    accountScope: Literal["shared", "separate"]
    preview: bool = False
    splitExisting: bool = False


MeshLink = Annotated[str, AfterValidator(lambda value: _bounded(value, 32768))]


class MeshConfigureRequest(Request):
    """Configure one of the local personal-mesh bridges."""
    nullable_fields = frozenset({"label"})
    action: Literal['add', 'update', 'rename', 'remove', 'status', 'force-leave'] = 'status'
    bridgeId: NodeId | None = None
    network: RelayNetwork | None = None
    bridgeLink: MeshLink | None = None
    relayId: RelayId | None = None
    label: str | None = None

    @model_validator(mode='after')
    def _action(self):
        if self.action in ('add', 'update'):
            if (self.network is None) == (self.bridgeLink is None):
                raise ValueError('add and update require either network or bridgeLink')
        elif self.network is not None or self.bridgeLink is not None:
            raise ValueError('network and bridgeLink apply only to add or update')
        if self.action in ('update', 'rename', 'remove') and self.bridgeId is None:
            raise ValueError('bridgeId is required for update, rename and remove')
        if self.action == 'add' and self.bridgeId is not None:
            raise ValueError('add creates its own bridgeId')
        if (self.relayId is not None) != (self.action == 'force-leave'):
            raise ValueError('relayId is required only for force-leave')
        if self.action == 'rename':
            if 'label' not in self.model_fields_set:
                raise ValueError('label is required for rename')
            if self.label is not None:
                if any(unicodedata.category(char) == 'Cc' for char in self.label):
                    raise ValueError('invalid bridge label')
                trimmed = self.label.strip()
                if not trimmed:
                    self.label = None
                else:
                    from .mesh_link import validate_bridge
                    validate_bridge({'v': 1, 'bridge': 'https://example.invalid',
                                     'bridgeToken': 'unconfigured', 'label': trimmed})
                    self.label = trimmed
        elif 'label' in self.model_fields_set:
            raise ValueError('label applies only to rename')
        return self


class MeshInviteRequest(Request):
    """Create a single-use pairing invitation."""
    bridgeId: NodeId | None = None
    direction: Literal["one-way", "bidirectional"] = "one-way"


class MeshInviteRevokeRequest(Request):
    """Revoke an unclaimed pairing invitation."""
    inviteId: NodeId


class MeshPairRequest(Request):
    """Redeem a single-use hmb-pair:// invitation."""
    target: MeshLink


class InboundRevokeRequest(Request):
    """Revoke a remote board's inbound authorization."""
    boardId: NodeId


class InboundStopRequest(InboundRevokeRequest):
    """Stop a specific inbound attempt, bound to its dispatch ledger."""
    nodeId: NodeId
    taskId: NodeId
    attemptId: NodeId
    generation: Annotated[int, Field(ge=1)]
    ledgerId: NodeId


HOST_REQUESTS: dict[str, type[Request]] = {
    "create": CreateRequest, "amend": AmendRequest, "submit": SubmitRequest,
    "await": AwaitRequest, "get": GetRequest, "inquire": InquireRequest,
    "continue": ContinueRequest, "accept": AcceptRequest,
    "interrupt": InterruptRequest, "cancel": CancelRequest,
    "console": ConsoleRequest,
}
OPERATIONS_REQUESTS: dict[str, type[Request]] = {
    "health": EmptyRequest, "harnesses": HarnessesRequest,
    "harness-set": HarnessSetRequest, "cooling-clear": CoolingClearRequest,
    "runtime": RuntimeRequest, "install": EmptyRequest, "paths": EmptyRequest, "c4-install": C4InstallRequest,
    "autostart": AutostartRequest,
    "bridge": BridgeRequest,
    "storage-plan": StoragePlanRequest, "storage-apply": StorageApplyRequest,
    "worker-sessions": EmptyRequest,
    "restart": ServiceControlRequest, "stop": ServiceControlRequest,
    "relocate": RelocateRequest,
    "node-pair": NodePairRequest, "node-revoke": NodeSelectionRequest,
    "node-list": EmptyRequest, "node-rename": NodeRenameRequest,
    "node-account-scope": NodeAccountScopeRequest, "node-workspace-root": NodeWorkspaceRootRequest,
    "mesh-configure": MeshConfigureRequest, "mesh-invite": MeshInviteRequest,
    "mesh-invite-revoke": MeshInviteRevokeRequest, "mesh-pair": MeshPairRequest,
    "inbound-list": EmptyRequest, "inbound-stop": InboundStopRequest, "inbound-revoke": InboundRevokeRequest,
}
ROLE_REQUESTS: dict[str, type[Request]] = {
    "submit": LeadSubmitRequest, "get": RoleGetRequest, "await": AwaitRequest,
    "inquire": InquireRequest, "continue": RoleContinueRequest, "accept": AcceptRequest,
    "interrupt": InterruptRequest, "cancel": CancelRequest,
    "suggest": SuggestRequest, "list": LeadListRequest,
}


class HelpRequest(Request):
    """Local `help [operations|role] [METHOD]` argument grammar."""
    arguments: Annotated[list[str], Field(max_length=2)] = Field(default_factory=list)

    @property
    def audience(self) -> Literal["host", "operations", "role"]:
        return self.arguments[0] if self.arguments and self.arguments[0] in ("operations", "role") else "host"

    @property
    def method(self) -> str | None:
        if not self.arguments:
            return None
        return (self.arguments[1] if len(self.arguments) == 2 else None) if self.audience != "host" else self.arguments[0]

    @model_validator(mode="after")
    def _grammar(self):
        if len(self.arguments) == 2 and self.arguments[0] not in ("operations", "role"):
            raise ValueError("two help arguments require operations or role before METHOD")
        registries = {"host": HOST_REQUESTS, "operations": OPERATIONS_REQUESTS, "role": ROLE_REQUESTS}
        method = self.method
        if method is not None and method not in registries[self.audience]:
            allowed = ", ".join(registries[self.audience])
            raise ValueError(f"unknown {self.audience} help method {method!r}; allowed: {allowed}")
        return self


OPERATION_TO_METHOD = {
    "workflow_create": "create", "workflow_amend": "amend", "workflow_submit": "submit",
    "workflow_get": "get", "workflow_continue": "continue", "workflow_accept": "accept",
    "workflow_interrupt": "interrupt", "workflow_cancel": "cancel",
    "inquiry_observe": "inquire", "workflow_suggest": "suggest", "task_list": "list",
    "capabilities": "harnesses", "harness_set": "harness-set", "cooling_clear": "cooling-clear",
    "runtime_info": "runtime", "storage_plan": "storage-plan", "storage_apply": "storage-apply",
    "worker_sessions": "worker-sessions",
    "project_relocate": "relocate",
    "service_control": "stop",
    **{method.replace("-", "_"): method for method in OPERATIONS_REQUESTS
       if method.startswith(("node-", "mesh-", "inbound-"))},
}


def request_model(name: str, *, audience: Literal["host", "operations", "role", "service", "lead", "local"] = "host") -> type[Request]:
    """Select the one request model for a CLI audience or named operation."""
    if audience == "local" and name == "output":
        return OutputRequest
    if audience == "local" and name == "help":
        return HelpRequest
    normalized_name = name.replace(".", "_")
    method = OPERATION_TO_METHOD.get(normalized_name, normalized_name)
    if audience == "service":
        if method == "get":
            return GetWireRequest
        if method in GROUP_WIRE_REQUESTS:
            return GROUP_WIRE_REQUESTS[method]
        if method == "node-pair":
            return NodePairWireRequest
        if method == "console":
            return ConsoleWireRequest
        if normalized_name == "service_control":
            return ServiceControlWireRequest
        return HOST_REQUESTS.get(method) or OPERATIONS_REQUESTS.get(method) or ROLE_REQUESTS[method]
    if audience == "lead":
        if method == "submit":
            return LeadSubmitRequest
        return ROLE_REQUESTS[method]
    registry = {"host": HOST_REQUESTS, "operations": OPERATIONS_REQUESTS, "role": ROLE_REQUESTS}[audience]
    return registry[method]


def parse_request(name: str, payload: dict, *, audience: Literal["host", "operations", "role", "service", "lead", "local"] = "host") -> Request:
    """Validate one JSON request and report field paths in a board error."""
    model = request_model(name, audience=audience)
    try:
        return model.model_validate(payload)
    except ValidationError as error:
        issues = error.errors(include_url=False, include_context=False, include_input=False)
        details = []
        for issue in issues[:8]:
            location = ".".join(str(part) for part in issue["loc"]) or "$"
            details.append({"field": location, "message": issue["msg"], "type": issue["type"]})
        first = details[0]
        raise BoardError("INVALID_ARGUMENT", f"{first['field']}: {first['message']}", field=first["field"], issues=details) from None


def dump_request(request: Request) -> dict:
    """Return the exact validated camelCase wire fields without optional omissions."""
    return request.model_dump(exclude_unset=True, mode="json")


def parse_output(payload: dict) -> tuple[dict, Literal["brief", "full"]]:
    """Validate and remove the CLI-only projection choice through Pydantic."""
    remaining = dict(payload)
    raw = {"output": remaining.pop("output")} if "output" in remaining else {}
    return remaining, parse_request("output", raw, audience="local").output
