import i18n from "i18next";
import { z } from "zod";
import { ApiError } from "../api";
import { parseActor } from "../actor";
import { blockingTaskSchema, executionTargetSchema } from "../types";
import { isReason } from "../reason";
import type { Reason } from "../reason";
import { parseInputFailure } from "./input-failure";
import type { ActivityPhase, Actor, ProviderRejection, RoutingMode, Task, TokenUsage } from "../types";
import type {
  Activity, Artifact, Attempt, Audit, AuditRequest, Basis, Buddy, Cancellation, CompactRequest, Continuation,
  CumulativePatch, Ending, Inquiries, Inquiry, InquiryState, Integration, Interruption, OpenRequest, ResultTurn,
  Routing, RoutingEntry, TaskView, Turn, Workflow,
} from "./types";

/**
 * The one place a reply of the board is checked, against the views the service
 * builds. Each reader refuses a reply whose shape is not the recorded one with
 * the same read failure; code after it trusts what it returns. A field the
 * service may leave null is read as null; a field it always sends is required.
 */
type Rec = Record<string, unknown>;

function refuse(what: string): never {
  throw new ApiError("INVALID_RESPONSE", () => i18n.t("error.incomplete", { ns: "taskDetail", what }));
}
function rec(value: unknown, what: string): Rec {
  if (!value || typeof value !== "object" || Array.isArray(value)) refuse(what);
  return value as Rec;
}
function recOrNull(value: unknown, what: string): Rec | null {
  return value === null || value === undefined ? null : rec(value, what);
}
function str(value: unknown, what: string): string {
  if (typeof value !== "string") refuse(what);
  return value as string;
}
function strOrNull(value: unknown, what: string): string | null {
  return value === null || value === undefined ? null : str(value, what);
}
function reasonOrNull(value: unknown, what: string): Reason | null {
  if (value === null || value === undefined) return null;
  return isReason(value) ? value : refuse(what);
}
function int(value: unknown, what: string): number {
  if (!Number.isSafeInteger(value)) refuse(what);
  return value as number;
}
function intOrNull(value: unknown, what: string): number | null {
  return value === null || value === undefined ? null : int(value, what);
}
function bool(value: unknown, what: string): boolean {
  if (typeof value !== "boolean") refuse(what);
  return value as boolean;
}
function boolOrNull(value: unknown, what: string): boolean | null {
  return value === null || value === undefined ? null : bool(value, what);
}
function list(value: unknown, what: string): unknown[] {
  if (!Array.isArray(value)) refuse(what);
  return value as unknown[];
}
function strings(value: unknown, what: string): string[] {
  return value === null || value === undefined ? [] : list(value, what).map(item => str(item, what));
}
function oneOf<T extends string>(value: unknown, allowed: readonly T[], what: string): T {
  if (!allowed.includes(value as T)) refuse(what);
  return value as T;
}
/** An actor as the board writes it; one that is present but not that form is not read. */
function actorOrNull(value: unknown, what: string): Actor | null {
  if (value === null || value === undefined) return null;
  return parseActor(value) ?? refuse(what);
}
function actor(value: unknown, what: string): Actor {
  return actorOrNull(value, what) ?? refuse(what);
}

const selectedBuddySchema = z.object({
  nodeId: z.string().optional(), nodeAlias: z.string().optional(),
  harness: z.string(), provider: z.string(), model: z.string(), effort: z.string(), alias: z.string().nullable(),
}).strict();

function parseSelectedBuddy(value: unknown, what: string): RoutingEntry["selectedBuddy"] {
  if (value === null || value === undefined) return null;
  const parsed = selectedBuddySchema.safeParse(value);
  return parsed.success ? parsed.data : refuse(what);
}

function parseExecutionTarget(value: unknown, what: string) {
  const parsed = executionTargetSchema.safeParse(value);
  return parsed.success ? parsed.data : refuse(what);
}

function parseBuddy(value: unknown, what: string): Buddy | null {
  const buddy = recOrNull(value, what);
  return buddy && {
    ...(buddy.nodeId === undefined ? {} : { nodeId: str(buddy.nodeId, what) }),
    ...(buddy.nodeAlias === undefined ? {} : { nodeAlias: str(buddy.nodeAlias, what) }),
    ...(buddy.alias === undefined ? {} : { alias: strOrNull(buddy.alias, what) }),
    harness: str(buddy.harness, what), provider: str(buddy.provider, what),
    model: str(buddy.model, what), effort: str(buddy.effort, what),
  };
}

/** The parts of a buddy a frozen constraint or an exclusion names. */
function partialBuddy(value: unknown, what: string): Partial<Buddy> {
  const buddy = rec(value, what);
  const part = (key: keyof Buddy) => (buddy[key] === undefined || buddy[key] === null ? {} : { [key]: str(buddy[key], what) });
  return { ...part("nodeId"), ...part("nodeAlias"), ...part("harness"), ...part("provider"), ...part("model"), ...part("effort") };
}

/**
 * One execution's native usage. A usage that cannot be read as the recorded
 * per-execution shape is unknown, never a number made up from it.
 */
export function parseTokenUsage(value: unknown): TokenUsage | null {
  if (!value || typeof value !== "object" || Array.isArray(value)) return null;
  const row = value as Rec;
  if (row.scope !== "attempt" || typeof row.source !== "string" || !row.source.trim()) return null;
  const counts: Record<"inputTokens" | "cachedInputTokens" | "outputTokens", number | null> = {
    inputTokens: null, cachedInputTokens: null, outputTokens: null,
  };
  for (const key of ["inputTokens", "cachedInputTokens", "outputTokens"] as const) {
    const raw = row[key];
    if (raw === null || raw === undefined) continue;
    if (!Number.isSafeInteger(raw) || (raw as number) < 0) return null;
    counts[key] = raw as number;
  }
  const inputBasis = row.inputBasis === "includes-cached" || row.inputBasis === "excludes-cached" ? row.inputBasis : "includes-cached";
  if (inputBasis === "includes-cached" && counts.cachedInputTokens !== null && counts.inputTokens !== null && counts.cachedInputTokens > counts.inputTokens) return null;
  const completeness = row.completeness === "complete" || row.completeness === "partial" || row.completeness === "unknown"
    ? row.completeness : undefined;
  return { ...counts, source: row.source, scope: "attempt", inputBasis, ...(completeness ? { completeness } : {}) };
}

function parseProviderRejection(value: unknown, field: string): ProviderRejection | null {
  const row = recOrNull(value, field);
  if (!row) return null;
  const code = oneOf(row.code, ["quota-exceeded", "rate-limited", "overloaded", "content-policy"] as const, field);
  const message = strOrNull(row.message, `${field}.message`)?.trim();
  return { code, ...(message ? { message } : {}) };
}

function parseTurn(value: unknown): Turn {
  const turn = rec(value, "turn");
  const routing = recOrNull(turn.routing, "turn.routing");
  const failure = parseProviderRejection(turn.providerRejection, "turn.providerRejection");
  return {
    turnId: str(turn.turnId, "turn.turnId"), turnIndex: int(turn.turnIndex, "turn.turnIndex"),
    attemptId: str(turn.attemptId, "turn.attemptId"), expectedSeconds: intOrNull(turn.expectedSeconds, "turn.expectedSeconds"),
    resumeMode: str(turn.resumeMode, "turn.resumeMode"), sessionId: strOrNull(turn.sessionId, "turn.sessionId"),
    state: str(turn.state, "turn.state"), disposition: strOrNull(turn.disposition, "turn.disposition"),
    createdAt: str(turn.createdAt, "turn.createdAt"), updatedAt: str(turn.updatedAt, "turn.updatedAt"),
    buddy: parseBuddy(turn.buddy, "turn.buddy"),
    checkout: oneOf(turn.checkout, ["none", "worktree", "existing"] as const, "turn.checkout"),
    projectKind: oneOf(turn.projectKind, ["git", "folder"] as const, "turn.projectKind"),
    access: oneOf(turn.access, ["read", "write", "full"] as const, "turn.access"),
    routing: routing && { decisionId: strOrNull(routing.decisionId, "turn.routing"), buddyRevision: int(routing.buddyRevision, "turn.routing") },
    tokenUsage: parseTokenUsage(turn.tokenUsage),
    inputFailure: parseInputFailure(turn.inputFailure, "turn.inputFailure"),
    ...(failure ? { providerRejection: failure } : {}),
  };
}

/** A turn with its result; a turn that has returned nothing has no `summary` yet. */
function parseResultTurn(value: unknown): ResultTurn {
  const turn = rec(value, "turn");
  return { ...parseTurn(value), summary: strOrNull(turn.summary, "turn.summary"), remaining: strings(turn.remaining, "turn.remaining") };
}

function parseCompactRequest(value: unknown): CompactRequest {
  const request = rec(value, "request");
  return {
    reason: reasonOrNull(request.reason, "request.reason"),
    inputFailure: parseInputFailure(request.inputFailure, "request.inputFailure"),
    requestId: str(request.requestId, "request.requestId"), decisionId: strOrNull(request.decisionId, "request.decisionId"),
    state: oneOf(request.state, ["open", "resolved", "superseded", "cancelled"] as const, "request.state"), createdAt: str(request.createdAt, "request.createdAt"),
    decidedAt: strOrNull(request.decidedAt, "request.decidedAt"),
    routing: bool(request.routing, "request.routing"),
  };
}

function parseOpenRequest(value: unknown): OpenRequest {
  const request = rec(value, "request");
  const problem = recOrNull(request.preparationError, "request.preparationError");
  return {
    ...parseCompactRequest(value),
    summary: strOrNull(request.summary, "request.summary"),
    reason: reasonOrNull(request.reason, "request.reason"),
    attempted: strOrNull(request.attempted, "request.attempted"),
    neededWork: strings(request.neededWork, "request.neededWork"),
    expectedArtifacts: strings(request.expectedArtifacts, "request.expectedArtifacts"),
    acceptance: strOrNull(request.acceptance, "request.acceptance"),
    preparationError: problem && { code: str(problem.code, "request.preparationError"), message: str(problem.message, "request.preparationError") },
  };
}

function parsePatch(value: unknown): CumulativePatch | null {
  const patch = recOrNull(value, "cumulativePatch");
  return patch && {
    baseCommit: strOrNull(patch.baseCommit, "cumulativePatch"),
    path: strOrNull(patch.path, "cumulativePatch"), sha256: strOrNull(patch.sha256, "cumulativePatch"),
    changedPaths: strings(patch.changedPaths, "cumulativePatch"),
  };
}

const OUTPUT_KINDS = ["output", "resolved-output", "partial-output", "result"] as const;
const fileRefSchema = z.object({ path: z.string(), sha256: z.string() });
const sealedEvidenceSchema = z.object({ snapshotSha256: z.string(), tree: z.string() });
const integrationSourceSchema = z.discriminatedUnion("kind", [
  z.object({ kind: z.literal("commits"), baseCommit: z.string(), headCommit: z.string() }),
  z.object({ kind: z.literal("patch"), baseCommit: z.string(), path: z.string(), sha256: z.string() }),
]);

/**
 * The sealed outputs of the micro task. Its other seals (the input it was
 * delegated with, the input and shared refs of each turn) carry no output and
 * are not drawn, so they are not read.
 */
function parseArtifacts(value: unknown): Artifact[] {
  return list(value, "workflow.artifacts").flatMap(item => {
    const artifact = rec(item, "artifact");
    if (!OUTPUT_KINDS.includes(artifact.kind as never)) return [];
    const kind = artifact.kind as Artifact["kind"];
    const contentForm = oneOf(artifact.contentForm, ["sealed-inline-v1", "record-reference", "result-reference"] as const, "artifact.contentForm");
    if ((kind === "result") !== (contentForm === "result-reference")) refuse("artifact.contentForm");
    const sealedEvidence = kind === "result" ? null : sealedEvidenceSchema.safeParse(artifact.sealedEvidence);
    if (sealedEvidence && !sealedEvidence.success && contentForm !== "sealed-inline-v1") refuse("artifact.sealedEvidence");
    if (contentForm === "record-reference" && !fileRefSchema.safeParse(artifact.recordFile).success) refuse("artifact.recordFile");
    const integrationSource = kind === "result" || artifact.integrationSource == null ? null : integrationSourceSchema.safeParse(artifact.integrationSource);
    if (integrationSource && !integrationSource.success) refuse("artifact.integrationSource");
    const resultFile = kind === "result" ? fileRefSchema.safeParse(artifact.resultFile) : null;
    if (resultFile && !resultFile.success) refuse("artifact.resultFile");
    return [{
      artifactId: str(artifact.artifactId, "artifact.artifactId"), kind,
      attemptId: str(artifact.attemptId, "artifact.attemptId"),
      contentForm,
      sealedEvidence: sealedEvidence?.success ? sealedEvidence.data : null,
      legacyEvidence: contentForm === "sealed-inline-v1" ? { manifestSha256: str(artifact.manifestSha256, "artifact.manifestSha256") } : null,
      integrationSource: integrationSource?.success ? integrationSource.data : null,
      runId: kind === "result" ? str(artifact.runId, "artifact.runId") : null,
      generation: kind === "result" ? int(artifact.generation, "artifact.generation") : null,
      resultFile: resultFile?.success ? resultFile.data : null,
      unsealedChanges: kind === "result" && artifact.unsealedChanges === true,
      diffPath: strOrNull(artifact.diffPath, "artifact.diffPath"),
      changedPaths: strings(artifact.changedPaths, "artifact.changedPaths"),
      partial: kind === "partial-output",
      verified: boolOrNull(artifact.verified, "artifact.verified"), final: boolOrNull(artifact.final, "artifact.final"),
      cumulativePatch: parsePatch(artifact.cumulativePatch),
    }];
  });
}

function parseIntegration(value: unknown): Integration {
  const integration = rec(value, "integration");
  const target = recOrNull(integration.target, "integration.target");
  const verification = recOrNull(integration.verification, "integration.verification") ?? {};
  const version = intOrNull(verification.version, "integration.verification.version");
  const differingPaths = list(verification.differingPaths ?? [], "integration.verification.differingPaths").map(item => {
    const path = rec(item, "integration.verification.differingPaths");
    return { path: str(path.path, "integration.verification.differingPaths.path"),
      expectedMode: strOrNull(path.expectedMode, "integration.verification.differingPaths.expectedMode"),
      expectedOid: strOrNull(path.expectedOid, "integration.verification.differingPaths.expectedOid"),
      artifactMode: strOrNull(path.artifactMode, "integration.verification.differingPaths.artifactMode"),
      artifactOid: strOrNull(path.artifactOid, "integration.verification.differingPaths.artifactOid") };
  });
  return {
    integrationId: str(integration.integrationId, "integration.integrationId"),
    artifactId: str(integration.artifactId, "integration.artifactId"),
    state: str(integration.state, "integration.state"), strategy: oneOf(integration.strategy,
      ["three-way", "three-way-adjusted", "merge", "patch", "not-required"] as const, "integration.strategy"),
    target: target && { path: strOrNull(target.path, "integration.target"), ref: strOrNull(target.ref, "integration.target") },
    beforeCommit: strOrNull(integration.beforeCommit, "integration.beforeCommit"),
    afterCommit: strOrNull(integration.afterCommit, "integration.afterCommit"),
    verification: { version, mergeBaseCommit: strOrNull(verification.mergeBaseCommit, "integration.verification.mergeBaseCommit"),
      expectedTree: strOrNull(verification.expectedTree, "integration.verification.expectedTree"), differingPaths,
      conflictingPaths: strings(verification.conflictingPaths, "integration.verification.conflictingPaths"),
      adjustments: strings(verification.adjustments, "integration.verification.adjustments"),
      hostPaths: strings(verification.hostPaths, "integration.verification.hostPaths"),
      artifactMode: strOrNull(verification.artifactMode, "integration.verification.artifactMode"),
      artifactOid: strOrNull(verification.artifactOid, "integration.verification.artifactOid"),
      note: strOrNull(verification.note, "integration.verification.note") },
    hostPaths: strings(verification.hostPaths, "integration.verification"),
    note: strOrNull(integration.note, "integration.note"),
    actor: actorOrNull(integration.actor, "integration.actor"), createdAt: str(integration.createdAt, "integration.createdAt"),
  };
}

function parseCancellation(value: unknown): Cancellation {
  const cancellation = rec(value, "cancellation");
  return {
    cancellationId: str(cancellation.cancellationId, "cancellation.cancellationId"),
    executionStatus: str(cancellation.executionStatus, "cancellation.executionStatus"),
    note: strOrNull(cancellation.note, "cancellation.note"), reason: reasonOrNull(cancellation.reason, "cancellation.reason"),
    artifactId: strOrNull(cancellation.artifactId, "cancellation.artifactId"),
    attemptId: strOrNull(cancellation.attemptId, "cancellation.attemptId"),
    actor: actor(cancellation.actor, "cancellation.actor"), createdAt: str(cancellation.createdAt, "cancellation.createdAt"),
  };
}

function parseInterruption(value: unknown): Interruption {
  const interruption = rec(value, "interruption");
  return {
    eventId: int(interruption.eventId, "interruption.eventId"),
    actor: actorOrNull(interruption.actor, "interruption.actor"),
    note: strOrNull(interruption.note, "interruption.note"),
  };
}

/** The frozen bounds in a routing view or a decision: what it could choose within. */
function parseBounds(source: Rec, what: string): Omit<Basis, "preferences"> {
  const basis = recOrNull(source.routingBasis, what);
  return {
    constraints: partialBuddy(source.constraints ?? {}, what),
    requiredCapabilities: strings(source.requiredCapabilities, what),
    candidateCount: basis ? intOrNull(basis.candidateCount, what) : null,
    excluded: basis ? list(basis.excludedBuddies, what).map(item => {
      const excluded = rec(item, what);
      return { buddy: partialBuddy(excluded, what), note: strOrNull(excluded.note, what)?.trim() || null };
    }) : [],
    overloadedModelServices: basis ? list(basis.overloadedModelServices, what).map(item => {
      const service = rec(item, what);
      return { ...(service.nodeId === undefined ? {} : { nodeId: str(service.nodeId, what) }),
        harness: str(service.harness, what), provider: str(service.provider, what), model: str(service.model, what),
        nativeCode: str(service.nativeCode, what), turnId: str(service.turnId, what) };
    }) : [],
    cooling: basis ? list(basis.coolingBuddies, what).map(item => {
      const cooled = rec(item, what);
      return { buddy: partialBuddy(cooled, what), coolingUntil: strOrNull(cooled.coolingUntil, what) };
    }) : [],
  };
}

function parseRouting(value: unknown): Routing | null {
  const routing = recOrNull(value, "routing");
  return routing && {
    status: str(routing.status, "routing.status"), decisionId: strOrNull(routing.decisionId, "routing.decisionId"),
    source: strOrNull(routing.source, "routing.source"), basis: { ...parseBounds(routing, "routing"), preferences: [] },
  };
}

function parseBlockingTask(value: unknown, what: string) {
  const parsed = blockingTaskSchema.safeParse(value);
  if (!parsed.success) refuse(what);
  return parsed.data;
}

/** The compact collaboration record of one micro task (`workflow_get {runId}`). */
export function parseWorkflow(value: unknown, runId: string): Workflow {
  const workflow = rec(value, "workflow");
  if (workflow.runId !== runId) refuse("workflow.runId");
  const counts = rec(workflow.counts, "workflow.counts");
  const shutdown = recOrNull(workflow.shutdown, "workflow.shutdown");
  const workspace = recOrNull(workflow.workspace, "workflow.workspace");
  const project = rec(workflow.project, "workflow.project");
  const taskSummary = rec(workflow.task, "workflow.task");
  return {
    executionTarget: parseExecutionTarget(workflow.executionTarget, "workflow.executionTarget"),
    runId, taskRevision: int(taskSummary.revision, "workflow.task.revision"), state: str(workflow.state, "workflow.state"),
    blockingTask: parseBlockingTask(workflow.blockingTask, "workflow.blockingTask"),
    buddy: parseBuddy(workflow.buddy, "workflow.buddy"),
    checkout: oneOf(workflow.checkout, ["none", "worktree", "existing"] as const, "workflow.checkout"),
    projectKind: oneOf(project.kind, ["git", "folder"] as const, "workflow.project.kind"),
    unsealedChanges: workflow.unsealedChanges === true,
    delegationAuthority: bool(workflow.delegationAuthority, "workflow.delegationAuthority"),
    routing: parseRouting(workflow.routing),
    turns: list(workflow.turns, "workflow.turns").map(parseTurn),
    currentTurn: workflow.currentTurn === null || workflow.currentTurn === undefined ? null : parseResultTurn(workflow.currentTurn),
    activeRequest: workflow.activeRequest === null || workflow.activeRequest === undefined ? null : parseOpenRequest(workflow.activeRequest),
    requests: list(workflow.requests, "workflow.requests").map(parseCompactRequest),
    counts: { turns: int(counts.turns, "workflow.counts"), openRequests: int(counts.openRequests, "workflow.counts") },
    ownedMicroTasks: list(workflow.ownedMicroTasks, "workflow.ownedMicroTasks").map(value => ({
      runId: str(rec(value, "owned micro task").runId, "ownedMicroTask.runId"),
    })),
    workspaceConflicts: list(workflow.workspaceConflicts, "workflow.workspaceConflicts").map(value => {
      const conflict = rec(value, "workspace conflict");
      return {
        conflictId: str(conflict.conflictId, "conflict.conflictId"),
        action: conflict.action == null ? null : oneOf(conflict.action, RESOLUTION_ACTIONS, "conflict.action"),
        actor: actorOrNull(conflict.actor, "conflict.actor"),
        note: strOrNull(conflict.note, "conflict.note"),
      };
    }),
    artifacts: parseArtifacts(workflow.artifacts),
    integrations: list(workflow.integrations, "workflow.integrations").map(parseIntegration),
    finalArtifactId: strOrNull(workflow.finalArtifactId, "workflow.finalArtifactId"),
    cancellation: workflow.cancellation == null ? null : parseCancellation(workflow.cancellation),
    interruption: workflow.interruption == null ? null : parseInterruption(workflow.interruption),
    cwd: workspace ? strOrNull(workspace.path, "workflow.workspace.path") : null,
    shutdown: shutdown && {
      selfConfirmed: bool(shutdown.selfConfirmed, "workflow.shutdown"),
      descendantsConfirmed: bool(shutdown.descendantsConfirmed, "workflow.shutdown"),
      unconfirmedCount: int(shutdown.unconfirmedCount, "workflow.shutdown"),
    },
  };
}

const RESOLUTION_ACTIONS = ["restore", "adopt", "abandon"] as const;
const RESOLUTION_STATES = ["open", "restored", "adopted", "abandoned"] as const;

function parseResolution(value: unknown) {
  const resolution = recOrNull(value, "audit.request.resolution");
  if (!resolution) return null;
  const legacy = resolution.legacy === true;
  const result = rec(legacy ? resolution.resolution : resolution.result, "resolution result");
  const parameters = recOrNull(resolution.parameters, "resolution parameters");
  return {
    conflictId: str(result.conflictId, "resolution.conflictId"),
    state: oneOf(result.state, RESOLUTION_STATES, "resolution.state"),
    action: legacy || parameters ? oneOf(legacy ? result.action : parameters?.resolution, RESOLUTION_ACTIONS, "resolution.action") : null,
    actor: legacy ? actorOrNull(result.actor, "resolution.actor") : null,
    note: parameters ? strOrNull(parameters.note, "resolution.note") : null,
    // A standalone resolution retains the requested input only if the workspace still blocked continuation.
    continuationBlocked: parameters !== null && Object.hasOwn(parameters, "input"),
  };
}

function parseAuditRequest(value: unknown): AuditRequest {
  const request = rec(value, "audit.request");

  return {
    ...parseOpenRequest(value),
    turnId: strOrNull(request.turnId, "audit.request.turnId"),
    resolution: parseResolution(request.resolution),
  };
}

function parseContinuation(value: unknown): Continuation {
  const continuation = rec(value, "audit.continuation");
  return {
    continuationId: str(continuation.continuationId, "audit.continuation"), requestId: strOrNull(continuation.requestId, "audit.continuation"), turnId: strOrNull(continuation.turnId, "audit.continuation"),
    input: str(continuation.input, "audit.continuation"), createdAt: str(continuation.createdAt, "audit.continuation"),
    kind: str(continuation.kind, "audit.continuation"), note: strOrNull(continuation.note, "audit.continuation"),
  };
}

function parseRoutingEntry(value: unknown): RoutingEntry {
  const entry = rec(value, "routingHistory");
  const mode = entry.routingMode;
  const exploration = rec(entry.exploration, "routingHistory.exploration");
  const routerIndex = intOrNull(entry.routerIndex, "routingHistory.routerIndex");
  if (routerIndex !== null && routerIndex < 0) refuse("routingHistory.routerIndex");
  const hasDomain = Object.prototype.hasOwnProperty.call(entry, "domainNodeId");
  const hasDomainName = Object.prototype.hasOwnProperty.call(entry, "domainNodeName");
  const hasTaskType = Object.prototype.hasOwnProperty.call(entry, "taskType");
  if (hasDomain !== hasTaskType || hasDomain !== hasDomainName) refuse("routingHistory.judgment");
  return {
    decisionId: str(entry.decisionId, "routingHistory.decisionId"), status: str(entry.status, "routingHistory.status"),
    routerIndex,
    exploration: {
      quota: bool(exploration.quota, "routingHistory.exploration.quota"),
      reselected: bool(exploration.reselected, "routingHistory.exploration.reselected"),
      preferredBuddyId: strOrNull(exploration.preferredBuddyId, "routingHistory.exploration.preferredBuddyId"),
    },
    source: strOrNull(entry.source, "routingHistory.source"),
    selectedBuddy: parseSelectedBuddy(entry.selectedBuddy, "routingHistory.selectedBuddy"),
    routerBuddy: parseBuddy(entry.routerBuddy, "routingHistory.routerBuddy"),
    routingMode: (mode === null || mode === undefined ? null : oneOf(mode, ["fast", "review"] as const, "routingHistory.routingMode")) as RoutingMode | null,
    reason: reasonOrNull(entry.reason, "routingHistory.reason"),
    note: strOrNull(entry.note, "routingHistory.note"),
    ...(hasDomain ? {
      domainNodeId: strOrNull(entry.domainNodeId, "routingHistory.domainNodeId"),
      domainNodeName: strOrNull(entry.domainNodeName, "routingHistory.domainNodeName"),
      taskType: oneOf(entry.taskType, ["create", "change", "debug", "verify", "review", "research", "write"] as const, "routingHistory.taskType"),
    } : {}),
  };
}

/** One page of the routing decisions of a micro task, newest first. */
type RoutingPage = { entries: RoutingEntry[]; nextCursor: number | null };

export function parseRoutingPage(value: unknown, runId: string): RoutingPage {
  const reply = rec(value, "routingHistory");
  if (reply.runId !== runId) refuse("routingHistory.runId");
  const history = rec(reply.routingHistory, "routingHistory");
  return { entries: list(history.entries, "routingHistory.entries").map(parseRoutingEntry), nextCursor: intOrNull(history.nextCursor, "routingHistory.nextCursor") };
}

/** The audit read: what the compact record leaves out, and the first page of the routing decisions. */
export function parseAudit(value: unknown, runId: string): { audit: Audit; routing: RoutingPage } {
  const reply = rec(value, "audit");
  if (reply.runId !== runId) refuse("audit.runId");
  const audit = rec(reply.audit, "audit");
  return {
    audit: {
      turns: list(audit.turns, "audit.turns").map(parseResultTurn),
      continuations: list(audit.continuations, "audit.continuations").map(parseContinuation),
      requests: list(audit.requests, "audit.requests").map(parseAuditRequest),
      cancellations: list(audit.cancellations, "audit.cancellations").map(parseCancellation),
      cancellationsTruncated: bool(audit.cancellationsTruncated, "audit.cancellationsTruncated"),
    },
    routing: parseRoutingPage(value, runId),
  };
}

/** What a routing decision was bound by when it was asked for (`selection_get {decisionId, includeAudit: true}`). */
export function parseBasis(value: unknown, decisionId: string): Basis {
  const decision = rec(rec(value, "decision").decision, "decision");
  if (decision.decisionId !== decisionId) refuse("decision.decisionId");
  const output = recOrNull(decision.output, "decision.output");
  const program = output && recOrNull(output.programSelection, "decision.output");
  return {
    ...parseBounds(decision, "decision"),
    preferences: program ? list(program.preferences ?? [], "decision.output").map(item => {
      const preference = rec(item, "decision.output");
      return {
        buddyId: str(preference.buddyId, "decision.output"), mode: oneOf(preference.mode, ["prefer", "pin", "exclude"] as const, "decision.output"),
        note: strOrNull(preference.note, "decision.output")?.trim() || null,
      };
    }) : [],
  };
}

const INQUIRY_STATES: readonly InquiryState[] = ["queued", "claimed", "delivered", "answered", "discarded", "unavailable"];

function parseInquiry(value: unknown): Inquiry {
  const message = rec(value, "message");
  const delivery = recOrNull(message.delivery, "message.delivery");
  const answer = recOrNull(message.answer, "message.answer");
  return {
    messageId: str(message.messageId, "message.messageId"), inquiryId: str(message.inquiryId, "message.inquiryId"), attemptId: strOrNull(message.attemptId, "message.attemptId"),
    question: str(message.question, "message.question"),
    createdAt: str(message.createdAt, "message.createdAt"), state: oneOf(message.state, INQUIRY_STATES, "message.state"),
    reason: reasonOrNull(message.reason, "message.reason"),
    note: strOrNull(message.note, "message.note"),
    deliveryMode: delivery?.admittedDelivery == null ? null : oneOf(delivery.admittedDelivery,
      ["realtime", "cooperative-checkpoint", "unsupported"] as const, "message.delivery.admittedDelivery"),
    deliveredAt: delivery ? strOrNull(delivery.deliveredAt, "message.delivery") : null,
    answer: answer && { text: str(answer.text, "message.answer"), at: strOrNull(answer.at, "message.answer"), truncated: bool(answer.truncated, "message.answer") },
  };
}

/** The inquiries of one micro task, oldest first; `limit` is how many were asked for. */
export function parseInquiries(value: unknown, limit: number): Inquiries {
  const messages = list(rec(value, "messages").messages, "messages").map(parseInquiry);
  return { items: messages.reverse(), more: messages.length >= limit };
}

const PHASES: readonly ActivityPhase[] = ["starting", "waiting-model", "streaming-model", "tool-running", "waiting-external", "waiting-host", "finishing", "unknown"];
const STOPPERS = ["host", "lead", "console", "service", "node-owner", "unknown"] as const;

export function parseActivity(value: unknown): Activity | null {
  const activity = recOrNull(value, "task.activity");
  if (!activity) return null;
  const counts = recOrNull(activity.counts, "task.activity.counts");
  const toolName = strOrNull(activity.toolName, "task.activity");
  const lastToolAt = strOrNull(activity.lastToolActivityAt, "task.activity");
  const lastNativeAt = strOrNull(activity.lastNativeActivityAt, "task.activity");
  const nativeSession = strOrNull(activity.nativeSessionId, "task.activity");
  const observedAt = strOrNull(activity.observedAt, "task.activity");
  const eventSeq = intOrNull(activity.eventSeq, "task.activity");
  return {
    phase: PHASES.includes(activity.phase as ActivityPhase) ? (activity.phase as ActivityPhase) : "unknown",
    observedAt, toolName,
    modelTurns: counts ? intOrNull(counts.modelTurns, "task.activity.counts") : null,
    toolCalls: counts ? intOrNull(counts.toolCalls, "task.activity.counts") : null,
    basis: toolName || lastToolAt ? "tool" : lastNativeAt || nativeSession ? "native" : observedAt || eventSeq !== null ? "phase" : "unknown",
  };
}

function parseAttempt(task: Rec): Attempt | null {
  const attempt = recOrNull(task.selectedAttempt, "task.selectedAttempt");
  if (!attempt) return null;
  const attemptId = str(attempt.attemptId, "task.selectedAttempt");
  const active = task.activeAttemptId === attemptId;
  const reminders = rec(attempt.reminders, "task.selectedAttempt.reminders");
  const receipt = recOrNull(attempt.result, "task.selectedAttempt.result");
  const providerRejection = parseProviderRejection(task.providerRejection, "task.providerRejection");
  const rejectionCode = providerRejection?.code ?? null;
  const initiator = attempt.stopInitiator ?? task.stopInitiator;
  const cancellation = recOrNull(task.cancellation, "task.cancellation");
  const cancelled = task.state === "cancelled" || task.state === "cancelling" || recOrNull(task.workflow, "task.workflow")?.state === "cancelled";
  const raw = strOrNull(receipt?.terminationReason, "task.selectedAttempt.result")?.trim() || strOrNull(task.terminationReason, "task.terminationReason")?.trim() || null;
  const who = cancellation ? actorOrNull(cancellation.actor, "task.cancellation") : null;
  const stopper = initiator === null || initiator === undefined ? null : oneOf(initiator, STOPPERS, "task.stopInitiator");
  const stoppedBy = stopper ?? (cancelled ? (who && (STOPPERS as readonly string[]).includes(who.role) ? who.role as (typeof STOPPERS)[number] : "unknown") : null);
  // Only a person who stopped it is named; the console and the service are the stopper, not a name.
  const named = who && (stoppedBy === "host" || stoppedBy === "lead") && who.role === stoppedBy ? who : null;
  // A run that is over and says no cause is not a normal end: its cause is unknown.
  const normal = !rejectionCode && (raw === "completed" || (raw === null && !cancelled && !["completed", "failed"].includes(task.state as string)));
  const ending: Ending | null = normal ? null : {
    cause: raw, stoppedBy: cancelled ? stoppedBy : null, actor: cancelled ? named : null,
    note: cancelled && cancellation ? strOrNull(cancellation.note, "task.cancellation.note") : null, rejectionCode,
    ...(providerRejection?.message ? { rejectionMessage: providerRejection.message } : {}),
  };
  return {
    attemptId, active,
    executionState: str(attempt.executionState, "task.selectedAttempt.executionState"),
    issues: list(attempt.issues, "task.selectedAttempt.issues").map(value => {
      const issue = rec(value, "task.selectedAttempt.issues");
      const observedAt = str(issue.observedAt, "task.selectedAttempt.issues.observedAt");
      if (!Number.isFinite(Date.parse(observedAt))) refuse("task.selectedAttempt.issues.observedAt");
      return {
        stage: str(issue.stage, "task.selectedAttempt.issues.stage"),
        code: str(issue.code, "task.selectedAttempt.issues.code"),
        message: str(issue.message, "task.selectedAttempt.issues.message"), observedAt,
      };
    }),
    startedAt: strOrNull(attempt.startedAt, "task.selectedAttempt"), finishedAt: strOrNull(attempt.finishedAt, "task.selectedAttempt"),
    error: strOrNull(attempt.error, "task.selectedAttempt"),
    releaseReason: reasonOrNull(attempt.releaseReason, "task.selectedAttempt.releaseReason"),
    overdue: active && bool(reminders.overdue, "task.selectedAttempt.reminders"),
    possiblyStuck: active && bool(reminders.possiblyStuck, "task.selectedAttempt.reminders"),
    activity: active ? parseActivity(task.activity) : null,
    ending,
    tokenUsage: parseTokenUsage(attempt.tokenUsage),
    shutdownConfirmed: bool(attempt.shutdownConfirmed, "task.selectedAttempt"),
  };
}

const LINEAGE_KINDS = ["micro-task"] as const;

function parseLineage(value: unknown): Rec {
  const lineage = rec(value, "task.lineage");
  oneOf(lineage.kind, LINEAGE_KINDS, "task.lineage.kind");
  parseExecutionTarget(lineage.executionTarget, "task.lineage.executionTarget");
  for (const key of ["parentRunId", "rootRunId", "rootLeadRunId"]) {
    if (lineage[key] === undefined) refuse(`task.lineage.${key}`);
    strOrNull(lineage[key], `task.lineage.${key}`);
  }
  if (lineage.project === undefined || lineage.buddy === undefined) refuse("task.lineage");
  const project = recOrNull(lineage.project, "task.lineage.project");
  if (project) {
    str(project.id, "task.lineage.project.id");
    oneOf(project.kind, ["git", "folder"] as const, "task.lineage.project.kind");
    str(project.label, "task.lineage.project.label");
    strOrNull(project.path, "task.lineage.project.path");
  }
  parseBuddy(lineage.buddy, "task.lineage.buddy");
  const ownership = recOrNull(lineage.leadOwnership, "task.lineage.leadOwnership");
  if (ownership) str(ownership.leadRunId, "task.lineage.leadOwnership.leadRunId");
  return lineage;
}

/**
 * The task view of one run, as `/tasks/<id>` answers. The shared presentation
 * helpers read the task as it came; what the detail reads itself is made
 * definite here.
 */
export function parseTask(value: unknown, runId: string): TaskView {
  const task = rec(value, "task");
  if (task.runId !== runId) refuse("task.runId");
  for (const key of ["task", "state", "cwd", "createdAt", "updatedAt"]) str(task[key], `task.${key}`);
  for (const key of ["acceptedAt", "reviewRejectedAt", "reviewRejectionNote", "activeAttemptId", "terminationReason"]) strOrNull(task[key], `task.${key}`);
  const lineage = parseLineage(task.lineage);
  const workflow = rec(task.workflow, "task.workflow");
  str(workflow.state, "task.workflow.state");
  parseBlockingTask(task.blockingTask, "task.blockingTask");
  parseBlockingTask(workflow.blockingTask, "task.workflow.blockingTask");
  for (const key of ["title", "macroTaskId"]) strOrNull(workflow[key], `task.workflow.${key}`);
  oneOf(workflow.checkout, ["none", "worktree", "existing"] as const, "task.workflow.checkout");
  oneOf(workflow.projectKind, ["git", "folder"] as const, "task.workflow.projectKind");
  if (workflow.cancellation !== undefined && workflow.cancellation !== null) parseCancellation(workflow.cancellation);
  if (workflow.interruption !== undefined && workflow.interruption !== null) parseInterruption(workflow.interruption);
  if (workflow.actions !== undefined) list(workflow.actions, "task.workflow.actions").map(item => str(item, "task.workflow.actions"));
  return {
    task: task as unknown as Task, updatedAt: task.updatedAt as string, acceptanceNote: strOrNull(task.acceptanceNote, "task.acceptanceNote"), attempt: parseAttempt(task),
    inputFailure: parseInputFailure(task.inputFailure, "task.inputFailure"),
    requestReason: reasonOrNull(workflow.requestReason, "task.workflow.requestReason"),
    lead: (lineage.rootLeadRunId ?? null) !== null,
  };
}
