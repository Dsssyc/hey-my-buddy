import type { Reason } from "../reason";
import type { InputFailure } from "./input-failure";
import type { MacroTaskTimeline, TimelineRow } from "../macro-task-types";
import type { Actor, ActivityPhase, BlockingTask, ExecutionTarget, ProviderRejection, RoutingMode, Task, TokenUsage } from "../types";

/** One buddy as the board records it, including any projected node and buddy aliases. */
export type Buddy = { nodeId?: string; nodeAlias?: string; alias?: string | null; harness: string; provider: string; model: string; effort: string };

/** One execution of a micro task, as the compact collaboration record indexes it. */
export type Turn = {
  turnId: string;
  turnIndex: number;
  attemptId: string;
  expectedSeconds: number | null;
  resumeMode: string;
  sessionId: string | null;
  state: string;
  disposition: string | null;
  createdAt: string;
  updatedAt: string;
  buddy: Buddy | null;
  /** The frozen route of this turn; null when it was not recorded. */
  routing: { decisionId: string | null; buddyRevision: number } | null;
  checkout: "none" | "worktree" | "existing";
  projectKind: "git" | "folder";
  access: "read" | "write" | "full";
  tokenUsage: TokenUsage | null;
  providerRejection?: ProviderRejection;
  inputFailure?: InputFailure;
};

/** A turn with its result; `summary` is null while the turn has returned nothing. */
export type ResultTurn = Turn & { summary: string | null; remaining: string[] };

export type CompactRequest = {
  reason?: Reason | null;
  inputFailure?: InputFailure;
  requestId: string;
  state: "open" | "resolved" | "superseded" | "cancelled";
  createdAt: string;
  decidedAt: string | null;
  decisionId: string | null;
  routing: boolean;
};

export type OpenRequest = CompactRequest & {
  summary: string | null;
  reason: Reason | null;
  attempted: string | null;
  neededWork: string[];
  expectedArtifacts: string[];
  acceptance: string | null;
  preparationError: { code: string; message: string } | null;
};

export type CumulativePatch = {
  baseCommit: string | null;
  path: string | null;
  sha256: string | null;
  changedPaths: string[];
};

/** An output seal or a fixed result from one turn. */
export type Artifact = {
  artifactId: string;
  kind: "output" | "resolved-output" | "partial-output" | "result";
  attemptId: string;
  contentForm: "sealed-inline-v1" | "record-reference" | "result-reference";
  sealedEvidence: { snapshotSha256: string; tree: string } | null;
  legacyEvidence: { manifestSha256: string } | null;
  integrationSource: { kind: "commits"; baseCommit: string; headCommit: string } | { kind: "patch"; baseCommit: string; path: string; sha256: string } | null;
  runId: string | null;
  generation: number | null;
  resultFile: { path: string; sha256: string } | null;
  unsealedChanges: boolean;
  diffPath: string | null;
  changedPaths: string[];
  partial: boolean;
  /** Stated only by a partial output, which is neither verified nor final; null for a sealed output, which states neither. */
  verified: boolean | null;
  final: boolean | null;
  cumulativePatch: CumulativePatch | null;
};

export type Integration = {
  integrationId: string;
  artifactId: string;
  state: string;
  strategy: "three-way" | "three-way-adjusted" | "merge" | "patch" | "not-required";
  target: { path: string | null; ref: string | null } | null;
  beforeCommit: string | null;
  afterCommit: string | null;
  verification: { version: number | null; mergeBaseCommit: string | null; expectedTree: string | null;
    differingPaths: { path: string; expectedMode: string | null; expectedOid: string | null;
      artifactMode: string | null; artifactOid: string | null }[];
    conflictingPaths: string[]; adjustments: string[]; hostPaths: string[];
    artifactMode: string | null; artifactOid: string | null; note: string | null };
  hostPaths: string[];
  note: string | null;
  actor: Actor | null;
  createdAt: string;
};

/** A Host or Lead terminal cancellation of a stopped micro task (`workflow_cancellations`). */
export type Cancellation = {
  cancellationId: string;
  executionStatus: string;
  note: string | null;
  reason: Reason | null;
  artifactId: string | null;
  attemptId: string | null;
  actor: Actor;
  createdAt: string;
};

/** A recorded non-terminal interrupt request (`workflow.interrupted` or its helpers). */
export type Interruption = {
  eventId: number;
  actor: Actor | null;
  note: string | null;
};

export type Routing = {
  status: string;
  decisionId: string | null;
  source: string | null;
  /** The bounds of the current route. */
  basis: Basis;
};

/** The compact collaboration record of a micro task (`workflow_get {runId}`). */
export type Workflow = {
  executionTarget: ExecutionTarget;
  runId: string;
  taskRevision: number;
  blockingTask?: BlockingTask;
  state: string;
  buddy: Buddy | null;
  checkout: "none" | "worktree" | "existing";
  projectKind: "git" | "folder";
  unsealedChanges: boolean;
  delegationAuthority: boolean;
  routing: Routing | null;
  /** The newest turns only; `counts.turns` is how many there are. */
  turns: Turn[];
  currentTurn: ResultTurn | null;
  activeRequest: OpenRequest | null;
  requests: CompactRequest[];
  counts: { turns: number; openRequests: number };
  ownedMicroTasks: { runId: string }[];
  workspaceConflicts: WorkspaceConflict[];
  artifacts: Artifact[];
  integrations: Integration[];
  finalArtifactId: string | null;
  cancellation: Cancellation | null;
  interruption: Interruption | null;
  cwd: string | null;
  shutdown: { selfConfirmed: boolean; descendantsConfirmed: boolean; unconfirmedCount: number } | null;
};

/** One full request of the audit, with any recorded workspace resolution. */
export type AuditRequest = OpenRequest & {
  turnId: string | null;
  resolution: WorkspaceResolution | null;
};

type ResolutionAction = "restore" | "adopt" | "abandon";
type ResolutionState = "open" | "restored" | "adopted" | "abandoned";

export type WorkspaceConflict = {
  conflictId: string;
  action: ResolutionAction | null;
  actor: Actor | null;
  note: string | null;
};

export type WorkspaceResolution = {
  conflictId: string;
  state: ResolutionState;
  action: ResolutionAction | null;
  actor: Actor | null;
  note: string | null;
  continuationBlocked: boolean;
};

export type Continuation = { continuationId: string; requestId: string | null; turnId: string | null; input: string; createdAt: string; kind: string; note: string | null };

/** What only the audit read carries (`workflow_get {runId, includeAudit: true}`). */
export type Audit = {
  turns: ResultTurn[];
  continuations: Continuation[];
  requests: AuditRequest[];
  cancellations: Cancellation[];
  cancellationsTruncated: boolean;
};

/** One recorded routing decision of a micro task (`workflow_get`'s `routingHistory`). */
export type RoutingEntry = {
  routerIndex: number | null;
  exploration: { quota: boolean; reselected: boolean; preferredBuddyId: string | null };
  decisionId: string;
  status: string;
  source: string | null;
  selectedBuddy: (Buddy & { alias: string | null }) | null;
  routerBuddy: Buddy | null;
  routingMode: RoutingMode | null;
  reason: Reason | null;
  note: string | null;
  /** Present together only when the Router recorded a judgment. Null means unclassified. */
  domainNodeId?: string | null;
  domainNodeName?: string | null;
  taskType?: "create" | "change" | "debug" | "verify" | "review" | "research" | "write";
};

/** What was frozen when a routing decision was asked for: the bounds the program chose within. */
export type Basis = {
  constraints: Partial<Buddy>;
  requiredCapabilities: string[];
  /** How many candidates were legal; null when it was not recorded. */
  candidateCount: number | null;
  excluded: { buddy: Partial<Buddy>; note: string | null }[];
  overloadedModelServices: { nodeId?: string; harness: string; provider: string; model: string; nativeCode: string; turnId: string }[];
  cooling: { buddy: Partial<Buddy>; coolingUntil: string | null }[];
  /** The preferences the program applied when it chose the only candidate. */
  preferences: { buddyId: string; mode: "prefer" | "pin" | "exclude"; note: string | null }[];
};

export type InquiryState = "queued" | "claimed" | "delivered" | "answered" | "discarded" | "unavailable";

export type Inquiry = {
  messageId: string;
  inquiryId: string;
  attemptId: string | null;
  question: string;
  createdAt: string;
  state: InquiryState;
  reason: Reason | null;
  note: string | null;
  deliveryMode: "realtime" | "cooperative-checkpoint" | "unsupported" | null;
  deliveredAt: string | null;
  answer: { text: string; at: string | null; truncated: boolean } | null;
};

export type Inquiries = {
  /** Oldest first. */
  items: Inquiry[];
  /** True when the board returned as many as asked for: earlier ones may not be listed. */
  more: boolean;
};

/** What the task view reports of the activity of the attempt that runs now. */
export type Activity = {
  phase: ActivityPhase;
  observedAt: string | null;
  toolName: string | null;
  modelTurns: number | null;
  toolCalls: number | null;
  /** What backs the report: a tool, native activity, or the phase alone (which says nothing of progress). */
  basis: "tool" | "native" | "phase" | "unknown";
};

export type Ending = {
  /** Why the execution stopped, as recorded; null when the cause is not recorded. */
  cause: string | null;
  /** Who stopped it, when it was stopped. */
  stoppedBy: "host" | "lead" | "console" | "service" | "node-owner" | "unknown" | null;
  actor: Actor | null;
  note: string | null;
  rejectionCode: ProviderRejection["code"] | null;
  rejectionMessage?: string | null;
};

/** The execution the task view's per-attempt facts are about: the one running, else the last one chosen. */
export type Attempt = {
  attemptId: string;
  executionState: string;
  issues: { stage: string; code: string; message: string; observedAt: string }[];
  active: boolean;
  startedAt: string | null;
  finishedAt: string | null;
  error: string | null;
  releaseReason: Reason | null;
  overdue: boolean;
  possiblyStuck: boolean;
  activity: Activity | null;
  /** Null when it ended as it should. */
  ending: Ending | null;
  tokenUsage: TokenUsage | null;
  shutdownConfirmed: boolean;
};

/** The task view of one micro task, with the parts the detail reads made definite. */
export type TaskView = {
  inputFailure?: InputFailure;
  requestReason?: Reason | null;
  /** For the presentation helpers the list shares; the detail reads its own facts from the fields beside it. */
  task: Task;
  updatedAt: string;
  acceptanceNote: string | null;
  attempt: Attempt | null;
  /** The micro task belongs to a Lead, whose decision it waits for. */
  lead: boolean;
};

/** What every pane of one micro task's detail draws from. */
export type Context = {
  view: TaskView;
  workflow: Workflow;
  /** Null until the audit has been read: what only it holds is then still to come. */
  audit: Audit | null;
  routing: RoutingEntry[];
  bases: Record<string, Basis>;
  inquiries: Inquiries | null;
  /** Where each inquiry is shown, by the key of the step: none is left out. */
  asked: Record<string, Inquiry[]>;
  timeline: MacroTaskTimeline | null;
  row: TimelineRow | null;
  nowMs: number;
  /** Opens another micro task's detail. */
  open: (runId: string) => void;
};
