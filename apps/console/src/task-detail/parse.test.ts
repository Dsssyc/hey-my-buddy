import { describe, expect, it } from "vitest";
import { ApiError } from "../api";
import { parseAudit, parseBasis, parseInquiries, parseRoutingPage, parseTask, parseTokenUsage, parseWorkflow } from "./parse";
import { at, HOST, LOCAL_TARGET, task } from "./task-detail.fixtures";

const usage = { inputTokens: 20000, cachedInputTokens: 15000, outputTokens: 800, source: "codex-native", scope: "attempt" };

describe("one execution's usage", () => {
  it("keeps the cached input inside the input and reads a partial record as it is", () => {
    expect(parseTokenUsage(usage)).toEqual({ ...usage, inputBasis: "includes-cached" });
    expect(parseTokenUsage({ ...usage, inputTokens: null, cachedInputTokens: null })).toMatchObject({ inputTokens: null, cachedInputTokens: null, outputTokens: 800 });
    expect(parseTokenUsage({ ...usage, completeness: "partial" })).toMatchObject({ completeness: "partial" });
  });

  it("keeps the basis the usage states, and lets a cache that is counted apart exceed the input", () => {
    expect(parseTokenUsage({ ...usage, inputBasis: "excludes-cached", inputTokens: 5000 })).toMatchObject({ inputBasis: "excludes-cached", inputTokens: 5000, cachedInputTokens: 15000 });
    expect(parseTokenUsage({ ...usage, inputBasis: "includes-cached" })).toMatchObject({ inputBasis: "includes-cached" });
  });

  it("is unknown, never a number made from a record that is not one", () => {
    expect(parseTokenUsage(null)).toBeNull();
    expect(parseTokenUsage(undefined)).toBeNull();
    expect(parseTokenUsage({ ...usage, inputTokens: 1.5 })).toBeNull();
    expect(parseTokenUsage({ ...usage, outputTokens: -1 })).toBeNull();
    expect(parseTokenUsage({ ...usage, outputTokens: "800" })).toBeNull();
    // The cache is a part of the input: more cache than input is contradictory.
    expect(parseTokenUsage({ ...usage, cachedInputTokens: 25000 })).toBeNull();
    // A usage that is not of one execution is a session's, which this view never shows.
    expect(parseTokenUsage({ ...usage, scope: "session" })).toBeNull();
    expect(parseTokenUsage({ ...usage, source: "" })).toBeNull();
  });
});

/** The seals the board writes for a micro task, in the shapes the service builds them in (see `_artifact_view`). */
const seals = [
  { artifactId: "s-in", kind: "input", attemptId: null, turnId: null, sourceTaskId: null, manifestSha256: "a".repeat(64), createdAt: "t", path: "/work/m1", baseCommit: "c1", inputCommit: "c1" },
  { artifactId: "s-turn", kind: "turn-input", attemptId: "a1", turnId: "t1", sourceTaskId: "m1", manifestSha256: "b".repeat(64), createdAt: "t", path: "/work/m1", baseCommit: "c1", inputCommit: "c1" },
  { artifactId: "s-refs", kind: "shared-refs", attemptId: "a1", turnId: "t1", sourceTaskId: "m1", manifestSha256: "c".repeat(64), createdAt: "t", sharedStash: { state: "observed" } },
];
const output = { artifactId: "o1", kind: "output", contentForm: "sealed-inline-v1", attemptId: "a1", turnId: "t1", sourceTaskId: "m1", manifestSha256: "d".repeat(64), createdAt: "t",
  sealedEvidence: { snapshotSha256: "e".repeat(64), tree: "2".repeat(40) }, diffPath: "/d.diff", diffSha256: "e".repeat(64), changedPaths: ["a.ts"], cumulativePatch: { baseCommit: "c1", path: "/p", sha256: "f".repeat(64), changedPaths: ["a.ts"] } };
const partial = { ...output, artifactId: "o2", kind: "partial-output", partial: true, verified: false, final: false, cumulativePatch: undefined };

const turn = { turnId: "t1", turnIndex: 1, attemptId: "a1", expectedSeconds: 1800, resumeMode: "initial", sessionId: null, state: "returned", disposition: "completed",
  createdAt: "x", updatedAt: "y", checkout: "worktree", projectKind: "git", access: "write", buddy: { harness: "codex", provider: "openai", model: "m", effort: "high" }, routing: { decisionId: null, buddyRevision: 1 }, tokenUsage: null };
const reply = (overrides: Record<string, unknown> = {}) => ({
  executionTarget: LOCAL_TARGET, runId: "m1", state: "executing", checkout: "worktree", project: { kind: "git" }, buddy: null, delegationAuthority: false, routing: null,
  turns: [], currentTurn: null, activeRequest: null, requests: [], counts: { turns: 0, openRequests: 0 }, ownedMicroTasks: [], workspaceConflicts: [], artifacts: [], integrations: [],
  finalArtifactId: null, cancellation: null, interruption: null, shutdown: null, workspace: null, task: { revision: 3 }, ...overrides,
});

describe("the compact collaboration record", () => {
  it.each(["existing", "worktree", "none", "scratch", "macro"])("reads checkout %s on the micro task and its turn", checkout => {
    const parsed = parseWorkflow(reply({ checkout, turns: [{ ...turn, checkout }] }), "m1");
    expect(parsed.checkout).toBe(checkout);
    expect(parsed.turns[0].checkout).toBe(checkout);
  });

  it("refuses an unknown checkout on the micro task and its turn", () => {
    expect(() => parseWorkflow(reply({ checkout: "remote" }), "m1")).toThrow(ApiError);
    expect(() => parseWorkflow(reply({ turns: [{ ...turn, checkout: "remote" }] }), "m1")).toThrow(ApiError);
  });

  it("reads a system request, a cancellation and an interrupt request with null authored text", () => {
    const reason = { code: "lead.result-refused", params: { disposition: "completed", unfinished: [{ runId: "child", state: "executing" }], total: 1 } };
    const cancellation = { cancellationId: "c", executionStatus: "failed", note: null, reason: { code: "lead.owned-cancelled", params: { leadRunId: "lead" } },
      artifactId: null, attemptId: null, actor: HOST, createdAt: "t" };
    const interruption = { eventId: 4, actor: null, note: null };
    const parsed = parseWorkflow(reply({ activeRequest: { requestId: "r", kind: "attention", state: "open", createdAt: "t", decidedAt: null,
      routing: false, summary: null, reason, preparationError: null },
      cancellation, interruption }), "m1");
    expect(parsed.activeRequest).toMatchObject({ summary: null, reason });
    expect(parsed.cancellation).toEqual({ ...cancellation, actor: { role: "host" } });
    expect(parsed.interruption).toEqual(interruption);
  });
  it("belongs to the run asked for, with a revision", () => {
    expect(parseWorkflow(reply(), "m1")).toMatchObject({ runId: "m1", taskRevision: 3, delegationAuthority: false, counts: { turns: 0, openRequests: 0 } });
  });

  it("refuses another run's record, and a record that lacks what the service always sends, all the same way", () => {
    for (const bad of [reply({ runId: "other" }), reply({ task: {} }), reply({ task: { revision: 1.5 } }), reply({ counts: { openRequests: 0 } }),
      reply({ checkout: undefined }), reply({ turns: "none" }), reply({ ownedMicroTasks: [{}] }), null, "text"]) {
      expect(() => parseWorkflow(bad, "m1")).toThrow(ApiError);
      expect(() => parseWorkflow(bad, "m1")).toThrow(expect.objectContaining({ code: "INVALID_RESPONSE" }));
    }
  });

  it("reads the seals of a real record: the input and each turn's seals have no attempt or no output, and are not drawn", () => {
    const parsed = parseWorkflow(reply({ artifacts: [output, partial, ...seals] }), "m1");
    expect(parsed.artifacts.map(item => [item.artifactId, item.kind, item.partial, item.verified, item.final])).toEqual([
      ["o1", "output", false, null, null], ["o2", "partial-output", true, false, false],
    ]);
    expect(parsed.artifacts[0]!.cumulativePatch).toMatchObject({ baseCommit: "c1", changedPaths: ["a.ts"] });
    expect(parsed.artifacts[1]!.cumulativePatch).toBeNull();
    // A sealed output must name its attempt: that is what files it under a turn.
    expect(() => parseWorkflow(reply({ artifacts: [{ ...output, attemptId: null }] }), "m1")).toThrow(ApiError);
    expect(() => parseWorkflow(reply({ artifacts: [{ ...output, contentForm: undefined }] }), "m1")).toThrow(ApiError);
  });

  it("reads a referenced output record with its file identity", () => {
    const referenced = { ...output, manifestSha256: undefined, contentForm: "record-reference", sealedEvidence: { snapshotSha256: "d".repeat(64), tree: "tree-1" },
      outputSnapshotSha256: "d".repeat(64), recordFile: { path: "/private/output.json", sha256: "e".repeat(64) } };
    const parsed = parseWorkflow(reply({ artifacts: [referenced] }), "m1");
    expect(parsed.artifacts[0]).toMatchObject({ contentForm: "record-reference",
      sealedEvidence: { snapshotSha256: "d".repeat(64), tree: "tree-1" } });
    expect(() => parseWorkflow(reply({ artifacts: [{ ...referenced, recordFile: undefined }] }), "m1")).toThrow(ApiError);
  });

  it("reads a user's lock, and a turn without its recorded route as unrecorded", () => {
    const parsed = parseWorkflow(reply({ turns: [{ ...turn, routing: null, buddy: null, tokenUsage: null }] }), "m1");
    expect(parsed.turns[0]).toMatchObject({ routing: null, tokenUsage: null, buddy: null });
  });

  it("reads a current turn that has returned nothing yet, and the routing bounds of the current route", () => {
    const parsed = parseWorkflow(reply({ currentTurn: turn, routing: { status: "completed", decisionId: "d1", source: "single-candidate",
      constraints: { harness: "dsh" }, requiredCapabilities: ["execution:dsh"], routingBasis: { candidateCount: 1, excludedBuddies: [{ harness: "dsh", provider: "p", model: "m", effort: "off", note: "排除低强度" }], overloadedModelServices: [], coolingBuddies: [] } } }), "m1");
    expect(parsed.currentTurn).toMatchObject({ summary: null, needed: null });
    expect(parsed.routing?.basis).toEqual({ constraints: { harness: "dsh" }, requiredCapabilities: ["execution:dsh"], candidateCount: 1,
      excluded: [{ buddy: { harness: "dsh", provider: "p", model: "m", effort: "off" }, note: "排除低强度" }], overloadedModelServices: [], cooling: [], preferences: [] });
  });

  it("reads an attention report and the separate Host action from the current turn", () => {
    const report = { ...turn, disposition: "attention", summary: "## 检查\n\n已核对范围。", needed: "请决定是否扩大范围" };
    const parsed = parseWorkflow(reply({ currentTurn: report, activeRequest: { requestId: "r", state: "open", createdAt: "t",
      decidedAt: null, routing: false, summary: report.needed, reason: null, preparationError: null } }), "m1");
    expect(parsed.currentTurn).toMatchObject({ disposition: "attention", summary: report.summary, needed: report.needed });
    expect(parsed.activeRequest?.summary).toBe(report.needed);
    expect(parsed.activeRequest).not.toHaveProperty("neededWork");
  });

  it("refuses a cancellation without its actor, and an actor that is not one", () => {
    const cancellation = { cancellationId: "c", attemptId: null, executionStatus: "failed", note: "n", artifactId: null,
      actor: { role: "host" }, createdAt: "t" };
    expect(parseWorkflow(reply({ cancellation }), "m1").cancellation?.actor).toEqual({ role: "host" });
    for (const actor of [null, { role: "robot", id: "x" }, { role: "lead" }]) {
      expect(() => parseWorkflow(reply({ cancellation: { ...cancellation, actor } }), "m1")).toThrow(ApiError);
    }
    expect(() => parseWorkflow(reply({ interruption: { eventId: "4", actor: null, note: null } }), "m1")).toThrow(ApiError);
  });

  it("reads an integration that needed none, with no target, and one that was verified", () => {
    const base = { integrationId: "i", artifactId: "o1", attemptId: "a1", state: "not-required", strategy: "not-required", target: null, beforeCommit: null, afterCommit: null,
      verification: {}, note: "只读", actor: { role: "host", id: "h" }, createdAt: "t" };
    const verified = { ...base, state: "verified", strategy: "merge", target: { kind: "checkout", path: "~/p", ref: "main" }, afterCommit: "c3",
      verification: { hostPaths: ["docs/a.md"] } };
    const [first, second] = parseWorkflow(reply({ integrations: [base, verified] }), "m1").integrations;
    expect(first).toMatchObject({ state: "not-required", target: null, hostPaths: [], note: "只读" });
    expect(second).toMatchObject({ target: { path: "~/p", ref: "main" }, afterCommit: "c3", hostPaths: ["docs/a.md"] });
  });
});

describe("the audit", () => {
  const result = { ...turn, summary: "结果\n\n还差一项", needed: null };
  const entry = { decisionId: "d1", status: "completed", source: "single-candidate", selectedBuddy: { nodeId: "node-local", nodeAlias: "local", harness: "dsh", provider: "p", model: "m", effort: "off", alias: "研究员" },
    routerBuddy: null, routerIndex: null, exploration: { quota: false, reselected: false, preferredBuddyId: null }, routingMode: "review", reason: null, note: null };
  const audit = { runId: "m1", audit: { turns: [result], continuations: [], requests: [], cancellations: [], cancellationsTruncated: false }, routingHistory: { entries: [entry], nextCursor: 12, total: 40 } };

  it("carries every turn with its result, the Host's inputs, the requests and the first page of the routes", () => {
    const parsed = parseAudit(audit, "m1");
    expect(parsed.audit.turns[0]).toMatchObject({ turnId: "t1", attemptId: "a1", summary: "结果\n\n还差一项", needed: null });
    expect(parsed.routing.entries).toEqual([{ decisionId: "d1", status: "completed", source: "single-candidate", routerBuddy: null, routerIndex: null, exploration: { quota: false, reselected: false, preferredBuddyId: null }, routingMode: "review", reason: null, note: null,
      selectedBuddy: { nodeId: "node-local", nodeAlias: "local", harness: "dsh", provider: "p", model: "m", effort: "off", alias: "研究员" } }]);
    expect(parsed.routing.nextCursor).toBe(12);
  });

  it("requires the current identity and nullable alias, and refuses frozen candidate payloads", () => {
    const read = (selectedBuddy: unknown) => parseAudit({ ...audit, routingHistory: { ...audit.routingHistory, entries: [{ ...entry, selectedBuddy }] } }, "m1");
    expect(read({ ...entry.selectedBuddy, alias: null }).routing.entries[0].selectedBuddy?.alias).toBeNull();
    const { alias: _alias, ...oldIdentity } = entry.selectedBuddy;
    for (const selected of [oldIdentity, { ...entry.selectedBuddy, alias: 4 }, { ...entry.selectedBuddy, nodeId: 4 }, { ...entry.selectedBuddy, nodeAlias: false }, { ...entry.selectedBuddy, label: "L" }, { ...entry.selectedBuddy, buddyId: "x" }]) {
      expect(() => read(selected)).toThrow();
    }
  });

  it("reads a turn that has returned nothing as one with no result yet", () => {
    const { summary: _summary, needed: _needed, ...bare } = result;
    expect(parseAudit({ ...audit, audit: { ...audit.audit, turns: [bare] } }, "m1").audit.turns[0]).toMatchObject({ summary: null, needed: null });
  });

  it("reads legacy, standalone and combined workspace resolutions", () => {
    const request = { requestId: "r", state: "resolved", summary: null, createdAt: "t", decidedAt: "t", routing: false };
    const result = { conflictId: "conflict-1", state: "restored", resolvedFingerprint: "fingerprint", artifactId: null };
    const [legacy, blocked, combined, open] = parseAudit({ ...audit, audit: { ...audit.audit, requests: [
      { ...request, resolution: { legacy: true, resolution: { conflictId: "old-conflict", action: "adopt", state: "adopted", actor: { role: "host" } } } },
      { ...request, resolution: { parameters: { resolution: "abandon", input: "Continue", note: "Review first" }, result: { ...result, state: "open" } } },
      { ...request, resolution: { result } },
      { ...request, state: "open", decidedAt: null, resolution: null },
    ] } }, "m1").audit.requests;
    expect(legacy!.resolution).toMatchObject({ conflictId: "old-conflict", action: "adopt", state: "adopted", actor: { role: "host" } });
    expect(blocked!.resolution).toMatchObject({ conflictId: "conflict-1", action: "abandon", state: "open", note: "Review first", continuationBlocked: true });
    expect(combined!.resolution).toMatchObject({ conflictId: "conflict-1", action: null, state: "restored", continuationBlocked: false });
    expect(open!.resolution).toBeNull();
  });

  it("refuses another run's audit, one without the routes, and a route in a mode that does not exist", () => {
    expect(() => parseAudit({ ...audit, runId: "other" }, "m1")).toThrow(ApiError);
    expect(() => parseAudit({ ...audit, routingHistory: undefined }, "m1")).toThrow(ApiError);
    expect(() => parseAudit({ ...audit, routingHistory: { entries: [{ ...entry, routingMode: "slow" }], nextCursor: null } }, "m1")).toThrow(ApiError);
  });

  it("reads exploration and Router position and refuses malformed facts", () => {
    const read = (patch: Record<string, unknown>) => parseRoutingPage({ runId: "m1", routingHistory: {
      entries: [{ ...entry, ...patch }], nextCursor: null,
    } }, "m1").entries[0];
    const exploration = { quota: true, reselected: true, preferredBuddyId: "dsh:p:m:max" };
    expect(read({ routerIndex: 1, exploration })).toMatchObject({ routerIndex: 1, exploration });
    for (const patch of [{ routerIndex: -1 }, { routerIndex: 0.5 }, { exploration: null },
      { exploration: { ...exploration, quota: "yes" } }, { exploration: { ...exploration, reselected: 1 } },
      { exploration: { ...exploration, preferredBuddyId: 3 } }]) expect(() => read(patch)).toThrow(ApiError);
  });

  it("reads a page of routes on its own, with the cursor that goes on", () => {
    const page = parseRoutingPage({ runId: "m1", routingHistory: { entries: [entry], nextCursor: null, total: 1 } }, "m1");
    expect(page.entries).toHaveLength(1);
    expect(page.nextCursor).toBeNull();
    expect(() => parseRoutingPage({ runId: "other", routingHistory: { entries: [], nextCursor: null } }, "m1")).toThrow(ApiError);
  });

  it("distinguishes an unclassified Router judgment from a historical route without one", () => {
    const parse = (judgment: Record<string, unknown>) => parseRoutingPage({ runId: "m1", routingHistory: {
      entries: [{ ...entry, ...judgment }], nextCursor: null,
    } }, "m1").entries[0]!;
    expect(parse({})).not.toHaveProperty("taskType");
    expect(parse({ domainNodeId: null, domainNodeName: null, taskType: "review" })).toMatchObject({
      domainNodeId: null, domainNodeName: null, taskType: "review",
    });
    expect(parse({ domainNodeId: "domain-1", domainNodeName: "界面工程", taskType: "change" })).toMatchObject({
      domainNodeId: "domain-1", domainNodeName: "界面工程", taskType: "change",
    });
    for (const invalid of [{ domainNodeId: null, taskType: "review" }, { domainNodeId: null, domainNodeName: null, taskType: "other" }]) {
      expect(() => parse(invalid)).toThrow(ApiError);
    }
  });
});

describe("what a decision was bound by", () => {
  const decision = { decisionId: "d1", constraints: { harness: "dsh" }, requiredCapabilities: ["execution:dsh"],
    routingBasis: { candidateCount: 1, excludedBuddies: [{ harness: "dsh", provider: "p", model: "m", effort: "off", note: "提交时排除低推理强度" }], overloadedModelServices: [],
      coolingBuddies: [{ harness: "codex", provider: "openai", model: "gpt-6.1-sol", effort: "high", coolingUntil: "2026-09-26T11:00:00Z" }] },
    output: { programSelection: { preferences: [{ buddyId: "dsh:p:m:max", mode: "pin", note: "当时固定此 buddy" }] } } };

  it("keeps the constraints, the capabilities, the exclusions with their notes and the preferences the program applied", () => {
    expect(parseBasis({ decision }, "d1")).toEqual({
      constraints: { harness: "dsh" }, requiredCapabilities: ["execution:dsh"], candidateCount: 1,
      excluded: [{ buddy: { harness: "dsh", provider: "p", model: "m", effort: "off" }, note: "提交时排除低推理强度" }],
      overloadedModelServices: [], cooling: [{ buddy: { harness: "codex", provider: "openai", model: "gpt-6.1-sol", effort: "high" }, coolingUntil: "2026-09-26T11:00:00Z" }],
      preferences: [{ buddyId: "dsh:p:m:max", mode: "pin", note: "当时固定此 buddy" }],
    });
  });

  it("is empty for a decision that recorded none of it, and refuses another decision's record or a mode that does not exist", () => {
    expect(parseBasis({ decision: { decisionId: "d1" } }, "d1")).toEqual({ constraints: {}, requiredCapabilities: [], candidateCount: null, excluded: [], overloadedModelServices: [], cooling: [], preferences: [] });
    expect(() => parseBasis({ decision }, "d2")).toThrow(ApiError);
    expect(() => parseBasis({ decision: { ...decision, output: { programSelection: { preferences: [{ buddyId: "x", mode: "like", note: null }] } } } }, "d1")).toThrow(ApiError);
  });

  it("requires every list supplied by the current routing-basis contract", () => {
    for (const field of ["excludedBuddies", "coolingBuddies", "overloadedModelServices"]) {
      const basis: Record<string, unknown> = { ...decision.routingBasis };
      delete basis[field];
      expect(() => parseBasis({ decision: { ...decision, routingBasis: basis } }, "d1")).toThrow(ApiError);
    }
  });
});

describe("the inquiries", () => {
  const message = (id: string, state: string, extra: Record<string, unknown> = {}) => ({ messageId: id, inquiryId: `question-${id}`, attemptId: "a1", question: "问", createdAt: "t", state, reason: null, delivery: null, answer: null, ...extra });

  it("lists the oldest first, as the board returns them newest first, and says when the page may not hold all", () => {
    const parsed = parseInquiries({ messages: [message("new", "delivered"), message("old", "answered", { answer: { text: "答", at: "t2", truncated: true } })] }, 2);
    expect(parsed.items.map(item => item.messageId)).toEqual(["old", "new"]);
    expect(parsed.items.map(item => item.inquiryId)).toEqual(["question-old", "question-new"]);
    expect(parsed.items[0]!.answer).toEqual({ text: "答", at: "t2", truncated: true });
    expect(parsed.more).toBe(true);
    expect(parseInquiries({ messages: [] }, 200)).toEqual({ items: [], more: false });
  });

  it("keeps an inquiry that names no attempt", () => {
    expect(parseInquiries({ messages: [message("x", "queued", { attemptId: null })] }, 200).items[0]!.attemptId).toBeNull();
  });

  it("reads admitted cooperative delivery from the stored delivery record", () => {
    const parsed = parseInquiries({ messages: [message("x", "queued", { delivery: { admittedDelivery: "cooperative-checkpoint" } })] }, 200);
    expect(parsed.items[0]!.deliveryMode).toBe("cooperative-checkpoint");
  });

  it("reads program reasons separately from a Host's original note and rejects a string reason", () => {
    const reason = { code: "inquiry-queued-at-attempt-end", params: {} };
    const note = " Host original note. 原文 ";
    const parsed = parseInquiries({ messages: [message("x", "unavailable", { reason, note })] }, 200).items[0]!;
    expect(parsed).toMatchObject({ reason, note });
    expect(() => parseInquiries({ messages: [message("x", "unavailable", { reason: "attempt ended" })] }, 200)).toThrow(ApiError);
  });

  it("refuses a state it does not know", () => {
    expect(() => parseInquiries({ messages: [message("x", "sent")] }, 200)).toThrow(ApiError);
    expect(() => parseInquiries({ messages: "none" }, 200)).toThrow(ApiError);
  });
});

describe("the task view", () => {
  const attempt = (overrides: Record<string, unknown> = {}) => ({ attemptId: "att-2", ...overrides });

  it("reads the selected execution's release reason and rejects its old string form", () => {
    const releaseReason = { code: "service-stopped-before-launch", params: {} };
    expect(parseTask(task({ selectedAttempt: attempt({ releaseReason }) }), "m1").attempt!.releaseReason).toEqual(releaseReason);
    expect(() => parseTask(task({ selectedAttempt: attempt({ releaseReason: "service stopped" }) }), "m1")).toThrow(ApiError);
  });

  it("belongs to the run asked for and carries what the detail reads, made definite", () => {
    const view = parseTask(task(), "m1");
    expect(view.task.task).toContain("实现微任务详情");
    expect(view).toMatchObject({ updatedAt: "2026-09-26T11:00:00Z", lead: false });
    expect(view.attempt).toMatchObject({ attemptId: "att-2", active: false, possiblyStuck: false, activity: null, ending: null });
    expect(() => parseTask(task({ runId: "other" }), "m1")).toThrow(ApiError);
    for (const key of ["task", "state", "cwd", "createdAt", "updatedAt", "lineage"]) {
      expect(() => parseTask({ ...task(), [key]: undefined }, "m1"), key).toThrow(ApiError);
    }
  });

  it("refuses malformed metadata and actors while accepting an unrecorded project", () => {
    expect(() => parseTask(task({ lineage: { ...task().lineage, kind: "other" } }), "m1")).toThrow(ApiError);
    expect(parseTask(task({ lineage: { ...task().lineage, project: null } }), "m1").task.lineage?.project).toBeNull();
    expect(() => parseTask(task({ lineage: { ...task().lineage, rootLeadRunId: 7 } }), "m1")).toThrow(ApiError);
    expect(() => parseTask(task({ state: "cancelled", cancellation: { actor: { role: "robot", id: "x" }, note: null } }), "m1")).toThrow(ApiError);
    expect(() => parseTask(task({ selectedAttempt: { reminders: null } }), "m1")).toThrow(ApiError);
  });

  it("accepts micro tasks with workflows, and refuses raw records", () => {
    expect(() => parseTask(task({ workflow: undefined }), "m1")).toThrow(ApiError);
    expect(() => parseTask(task({ lineage: { ...task().lineage, kind: "execution" } }), "m1")).toThrow(ApiError);
    expect(() => parseTask(task({ lineage: { ...task().lineage, kind: "decision" } }), "m1")).toThrow(ApiError);
    expect(parseTask(task({ lineage: { ...task().lineage, rootLeadRunId: "lead-1" } }), "m1").lead).toBe(true);
  });

  it("reads the reminders and the activity of the attempt that runs now, and of no other", () => {
    const reminders = { possiblyStuck: true, lastNativeEventAt: null, toolInProgress: false };
    const activity = { phase: "tool-running", observedAt: "t", toolName: "bash", counts: { modelTurns: 4, toolCalls: 9 }, lastToolActivityAt: "t", lastNativeActivityAt: "t", eventSeq: 7 };
    const running = parseTask(task({ state: "running", activeAttemptId: "att-2", activity, selectedAttempt: attempt({ reminders }) }), "m1").attempt!;
    expect(running).toMatchObject({ active: true, possiblyStuck: true });
    expect(running.activity).toEqual({ phase: "tool-running", observedAt: "t", toolName: "bash", modelTurns: 4, toolCalls: 9, basis: "tool" });
    const idle = parseTask(task({ state: "completed", activeAttemptId: null, activity, selectedAttempt: attempt({ reminders }) }), "m1").attempt!;
    expect(idle).toMatchObject({ active: false, possiblyStuck: false, activity: null });
  });

  it("keeps only the activity's own keys: no prompt, no tool arguments", () => {
    const activity = { phase: "tool-running", observedAt: "t", toolName: "apply_patch", prompt: "秘密", toolArguments: { secret: "x" } };
    const wire = JSON.stringify(parseTask(task({ state: "running", activeAttemptId: "att-2", activity }), "m1").attempt!.activity);
    expect(wire).toContain("apply_patch");
    expect(wire).not.toMatch(/秘密|secret|toolArguments|prompt/);
    // A report that is no record at all is no activity, and one with a phase nobody knows is a report of unknown progress.
    expect(parseTask(task({ state: "running", activeAttemptId: "att-2", activity: null }), "m1").attempt!.activity).toBeNull();
    expect(parseTask(task({ state: "running", activeAttemptId: "att-2", activity: { phase: "unknown" } }), "m1").attempt!.activity).toMatchObject({ phase: "unknown", basis: "unknown" });
  });

  it("says what backs an activity report: a tool, native activity, the phase alone, or nothing", () => {
    const basis = (activity: Record<string, unknown>) => parseTask(task({ state: "running", activeAttemptId: "att-2", activity }), "m1").attempt!.activity!.basis;
    expect(basis({ phase: "waiting-model", lastToolActivityAt: "t" })).toBe("tool");
    expect(basis({ phase: "waiting-model", nativeSessionId: "s" })).toBe("native");
    expect(basis({ phase: "waiting-model", lastNativeActivityAt: "t" })).toBe("native");
    expect(basis({ phase: "starting", observedAt: "t", eventSeq: 1 })).toBe("phase");
    expect(basis({ phase: "starting", eventSeq: 1 })).toBe("phase");
    expect(basis({ phase: "nonsense" })).toBe("unknown");
  });

  it("writes how an attempt ended: a normal end is none, any other has its cause, who stopped it, why, and a native limit", () => {
    expect(parseTask(task(), "m1").attempt!.ending).toBeNull();
    const stopped = parseTask(task({ state: "cancelled", cancellation: { actor: { role: "host" }, note: "不再需要" },
      selectedAttempt: attempt({ stopInitiator: "host", result: { terminationReason: "forced-stop" } }) }), "m1").attempt!.ending;
    expect(stopped).toEqual({ cause: "forced-stop", stoppedBy: "host", actor: { role: "host" }, note: "不再需要", rejectionCode: null });
    const limited = parseTask(task({ state: "failed", providerRejection: { code: "rate-limited" }, selectedAttempt: attempt({ result: { terminationReason: "harness-error" } }) }), "m1").attempt!.ending;
    expect(limited).toMatchObject({ cause: "harness-error", stoppedBy: null, rejectionCode: "rate-limited" });
    const overloaded = parseTask(task({ state: "failed", providerRejection: { code: "overloaded", nativeCode: "serverOverloaded" },
      selectedAttempt: attempt({ result: { terminationReason: "harness-error" } }) }), "m1").attempt!.ending;
    expect(overloaded).toMatchObject({ cause: "harness-error", rejectionCode: "overloaded" });
    // A stop with no recorded initiator is unknown, never a person.
    expect(parseTask(task({ state: "cancelled", selectedAttempt: attempt({ result: { terminationReason: "unknown-stop" } }) }), "m1").attempt!.ending).toMatchObject({ stoppedBy: "unknown" });
    const remoteStopped = parseTask(task({ state: "cancelled",
      selectedAttempt: attempt({ stopInitiator: "node-owner", result: { terminationReason: "node-owner-stop" } }) }), "m1").attempt!.ending;
    expect(remoteStopped).toEqual({ cause: "node-owner-stop", stoppedBy: "node-owner", actor: null, note: null, rejectionCode: null });
    expect(() => parseTask(task({ state: "failed", providerRejection: { code: "blocked" } }), "m1")).toThrow(ApiError);
  });

  it.each([["  Provider text\nSecond line  ", "Provider text\nSecond line"], ["   ", undefined], [undefined, undefined]])(
    "reads content-policy evidence from both task and turn records (%j)", (message, expected) => {
      const providerRejection = { code: "content-policy" as const, message };
      const parsed = parseWorkflow(reply({ turns: [{ ...turn, state: "failed", providerRejection }] }), "m1").turns[0];
      const ending = parseTask(task({ state: "failed", providerRejection }), "m1").attempt!.ending;
      expect(parsed.providerRejection).toEqual({ code: "content-policy", ...(expected ? { message: expected } : {}) });
      expect(ending?.rejectionCode).toBe("content-policy");
      expect(ending?.rejectionMessage).toBe(expected);
    },
  );

  it("still rejects an unknown provider code in turn records", () => {
    const payload = reply({ turns: [{ ...turn, providerRejection: { code: "unrecognized" } }] });
    expect(() => parseWorkflow(payload, "m1")).toThrow(/turn.providerRejection/);
  });

  it("keeps the basis a usage states", () => {
    const view = parseTask(task({ selectedAttempt: attempt({ tokenUsage: { ...usage, inputBasis: "excludes-cached", inputTokens: 100 } }) }), "m1");
    expect(view.attempt!.tokenUsage).toMatchObject({ inputBasis: "excludes-cached", inputTokens: 100, cachedInputTokens: 15000 });
  });
});


describe("selected execution issues", () => {
  const issue = { stage: "shutdown", code: "EXECUTION_UNKNOWN", message: "Native stop cannot be verified.", observedAt: at("11:00") };
  it("reads the execution state and all diagnostic fields", () => {
    expect(parseTask(task({ selectedAttempt: { executionState: "finalizing", shutdownConfirmed: false, issues: [issue] } }), "m1").attempt)
      .toMatchObject({ executionState: "finalizing", shutdownConfirmed: false, issues: [issue] });
  });
  it("rejects malformed execution diagnostics at the read boundary", () => {
    for (const field of ["stage", "code", "message", "observedAt"]) {
      for (const value of [undefined, 42]) {
        expect(() => parseTask(task({ selectedAttempt: { issues: [{ ...issue, [field]: value }] } }), "m1"), field).toThrow(ApiError);
      }
    }
    for (const issues of [undefined, null, {}, [{ ...issue, observedAt: "invalid" }]]) {
      expect(() => parseTask(task({ selectedAttempt: { issues } }), "m1")).toThrow(ApiError);
    }
    expect(() => parseTask(task({ selectedAttempt: { executionState: 42 } }), "m1")).toThrow(ApiError);
  });
});
