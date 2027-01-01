import { nodeSnapshotFields } from "./node-fixtures";
import { createElement, type ReactNode } from "react";
import { render, cleanup } from "@testing-library/react";
import { afterEach } from "vitest";

function textOf(message: ReactNode) { return render(createElement("div", null, message)).container.textContent!; }
afterEach(cleanup);
import { describe, expect, it } from "vitest";
import {
  makeDraft,
  publication,
  setPreference,
} from "./draft";
import {
  attentionIssues,
  blockingIssues,
  decisionAttention,
  decisionCandidates,
  executionCandidates,
  hasDecisionCapability,
  hasExecutionCapability,
  isDecisionCandidate,
  routerRefusal,
  fastRouterCandidates,
  isFastRouterCandidate,
} from "./policy";
import type { Buddy, Snapshot } from "./types";

const worker: Buddy = { nodeId: "node-local", nodeAlias: "local", isLocal: true, effortRank: null,
  buddyId: "dsh:deepseek-official:deepseek-flash:off",
  alias: null,
  harness: "dsh",
  provider: "deepseek-official",
  model: "deepseek-flash",
  effort: "off",
  available: true,
  enabled: true,
  capabilities: ["execution:dsh", "effort:off", "decision"],
  contextWindow: null,
  description: "",
  source: "catalog",
};
const retired: Buddy = {
  ...worker,
  buddyId: "dsh:deepseek-official:retired-model:max",
  model: "retired-model",
  effort: "max",
  available: false,
  enabled: false,
  unavailableReason: { code: "catalog.native-unavailable", params: {} },
};
const disabled: Buddy = { ...worker, buddyId: "dsh:deepseek-official:disabled:low", enabled: false };
const coder: Buddy = {
  ...worker,
  buddyId: "dsh:deepseek-official:no-decision:high",
  capabilities: ["execution:dsh"],
};
const otherHarness: Buddy = { ...worker, buddyId: "zcode:bigmodel-api:glm:high", harness: "zcode" };

function snapshot(buddies: Buddy[] = [worker], extra: Partial<Snapshot> = {}): Snapshot {
  return {
    ...nodeSnapshotFields, csrfToken: "csrf", eventCursor: 0,
    consoleSession: { id: "fixture-session" },

    configuration: { explorationEvery: 5, routerBuddyIds: [worker.buddyId], routerRetryIntervalSeconds: 600, defaultRoutingMode: "review" as const, modelResponseWaitSeconds: 60, profileBuddyId: null},
    buddies,
    preferences: [],

    models: [], modelCorrespondences: [],
    evidence: [],
    decisions: [],
    tasks: { runs: [], total: 0 },
    capabilities: {},
    ...extra,
  } as Snapshot;
}
describe("decision capability", () => {
  it("keeps fast and review Router eligibility separate", () => {
    const fast = { ...coder, capabilities: ["execution:dsh", "routing:fast"] };
    expect(isFastRouterCandidate(fast)).toBe(true);
    expect(isDecisionCandidate(fast)).toBe(false);
    expect(isFastRouterCandidate(worker)).toBe(false);
    expect(isDecisionCandidate(worker)).toBe(true);
    expect(fastRouterCandidates([fast, { ...fast, enabled: false }, { ...fast, available: false }])).toHaveLength(1);
    expect(routerRefusal(fast, "review")).toContain("所属 harness 尚不具备本地只读路由资格");
    expect(routerRefusal(worker, "fast")).toContain("所属 harness 尚不支持无工具路由调用");
    const baseline = makeDraft(snapshot([worker, fast]));
    expect(blockingIssues(baseline, { ...baseline, configuration: { ...baseline.configuration!, routerBuddyIds: [fast.buddyId], routerRetryIntervalSeconds: 600, defaultRoutingMode: "fast" } })).toEqual([]);
    expect(blockingIssues(baseline, { ...baseline, configuration: { ...baseline.configuration!, defaultRoutingMode: "fast" } })).toEqual([]);
    expect(blockingIssues(baseline, { ...baseline, configuration: { ...baseline.configuration!, routerBuddyIds: [fast.buddyId], routerRetryIntervalSeconds: 600} })).toEqual([]);
  });
  it("accepts a declared decision capability and never infers it from coding ability", () => {
    expect(hasDecisionCapability(worker)).toBe(true);
    expect(hasDecisionCapability({ ...worker, capabilities: ["decision"] })).toBe(true);
    expect(hasDecisionCapability(coder)).toBe(false);
    expect(hasDecisionCapability(undefined)).toBe(false);
    expect(isDecisionCandidate(coder)).toBe(false);
    expect(isDecisionCandidate(disabled)).toBe(false);
    expect(isDecisionCandidate({ ...worker, available: false })).toBe(false);
  });

  it("accepts only the recorded `decision` token, never an invented alias", () => {
    // Host populates the capability token exactly as `decision`.
    expect(hasDecisionCapability({ ...worker, capabilities: ["decision:dsh"] })).toBe(false);
    expect(hasDecisionCapability({ ...worker, capabilities: ["decision/dsh"] })).toBe(false);
    expect(hasDecisionCapability({ ...worker, capabilities: ["DECISION"] })).toBe(true);
    expect(hasDecisionCapability({ ...worker, capabilities: [" decision "] })).toBe(true);
    expect(hasDecisionCapability({ ...worker, capabilities: ["decision:"] })).toBe(false);
    expect(decisionCandidates([{ ...worker, capabilities: ["decision:dsh"] }])).toEqual([]);
  });

  it("offers enabled, available, decision-capable candidates in a stable order", () => {
    expect(decisionCandidates([coder, otherHarness, disabled, worker, retired]).map(p => p.buddyId))
      .toEqual([worker.buddyId, otherHarness.buddyId]);
  });

  it("explains why an effort's tag menu cannot make it the Router", () => {
    expect(routerRefusal(worker)).toBeNull();
    expect(routerRefusal(coder)).toContain("所属 harness 尚不具备本地只读路由资格");
    // The capability is reported first: it is the one reason the user cannot fix.
    expect(routerRefusal({ ...coder, enabled: false })).toContain("所属 harness 尚不具备本地只读路由资格");
    expect(routerRefusal({ ...worker, available: false })).toContain("不可用");
    expect(routerRefusal(disabled)).toContain("未启用");
  });

  it("rejects remote execution node buddies for Router, maintenance and profile roles", () => {
    const remote: Buddy = {
      ...worker,
      buddyId: "remote-router",
      nodeId: "node-win",
      nodeAlias: "win",
      isLocal: false,
      capabilities: ["execution:dsh", "decision", "routing:fast"],
    };
    expect(isDecisionCandidate(remote)).toBe(false);
    expect(isFastRouterCandidate(remote)).toBe(false);
    expect(decisionCandidates([worker, remote]).map(p => p.buddyId)).toEqual([worker.buddyId]);
    expect(fastRouterCandidates([{ ...worker, capabilities: ["routing:fast"] }, remote]).map(p => p.buddyId)).toEqual([worker.buddyId]);
    expect(routerRefusal(remote, "review")).toBe("Router 仅限本机 buddy");
    expect(routerRefusal(remote, "fast")).toBe("Router 仅限本机 buddy");
    const baseline = makeDraft(snapshot([worker, remote]));
    expect(blockingIssues(baseline, { ...baseline, configuration: { ...baseline.configuration!, routerBuddyIds: [remote.buddyId] } })).toHaveLength(1);
    expect(blockingIssues(baseline, { ...baseline, configuration: { ...baseline.configuration!, maintenanceBuddyId: remote.buddyId } })).toHaveLength(1);
    expect(blockingIssues(baseline, { ...baseline, configuration: { ...baseline.configuration!, profileBuddyId: remote.buddyId } })).toHaveLength(1);
  });
});

describe("execution capability admission", () => {
  const codex: Buddy = {
    ...worker,
    buddyId: "codex:openai:gpt-5:high",
    harness: "codex",
    provider: "openai",
    model: "gpt-5",
    effort: "high",
    capabilities: ["execution:codex", "input:text"],
  };

  it("accepts exactly the adapter's published `execution:<adapter>` token", () => {
    // `catalog.proposed_buddies` publishes this token for every executable
    // adapter, so Codex is admitted without a console-side harness list.
    expect(hasExecutionCapability(worker)).toBe(true);
    expect(hasExecutionCapability(codex)).toBe(true);
    expect(hasExecutionCapability(coder)).toBe(true);
    // A decision-only row, a mismatched adapter and invented aliases never pass.
    expect(hasExecutionCapability({ ...worker, capabilities: ["decision"] })).toBe(false);
    expect(hasExecutionCapability(otherHarness)).toBe(false);
    expect(hasExecutionCapability({ ...worker, capabilities: [] })).toBe(false);
    expect(hasExecutionCapability({ ...worker, capabilities: ["EXECUTION:DSH"] })).toBe(true);
    expect(hasExecutionCapability({ ...worker, capabilities: [" execution:dsh "] })).toBe(true);
    expect(hasExecutionCapability({ ...worker, capabilities: ["execution:"] })).toBe(false);
    expect(hasExecutionCapability({ ...worker, capabilities: ["execution:dsh:extra"] })).toBe(false);
    expect(hasExecutionCapability(undefined)).toBe(false);
  });

  it("offers only enabled, available, execution-capable candidates in a stable order", () => {
    expect(executionCandidates([worker, codex, otherHarness, disabled, retired]).map(p => p.buddyId))
      .toEqual([codex.buddyId, worker.buddyId]);
    expect(executionCandidates([{ ...codex, capabilities: ["decision"] }])).toEqual([]);
    expect(executionCandidates([{ ...codex, available: false }])).toEqual([]);
  });
});

describe("blocking new changes", () => {
  it("blocks enabling a buddy that is not currently available", () => {
    const baseline = makeDraft(snapshot([worker, retired]));
    const draft = {
      ...baseline,
      buddies: baseline.buddies.map(p => p.buddyId === retired.buddyId ? { ...p, enabled: true } : p),
    };
    const issues = blockingIssues(baseline, draft);
    expect(issues).toHaveLength(1);
    expect(issues[0].buddyId).toBe(retired.buddyId);
    expect(textOf(issues[0].message)).toContain("无法启用");
  });


  it("blocks a new pin for an unavailable buddy but allows prefer or exclude", () => {
    const baseline = makeDraft(snapshot([worker, retired]));
    const pinned = setPreference(baseline, retired.buddyId, "pin");
    expect(textOf(blockingIssues(baseline, pinned)[0].message)).toContain("无法固定");
    expect(blockingIssues(baseline, setPreference(baseline, retired.buddyId, "prefer"))).toEqual([]);
    expect(blockingIssues(baseline, setPreference(baseline, retired.buddyId, "exclude"))).toEqual([]);
  });

  it("blocks a new pin for an available but disabled buddy, matching the board", () => {
    const baseline = makeDraft(snapshot([worker, disabled]));
    const pinned = setPreference(baseline, disabled.buddyId, "pin");
    expect(textOf(blockingIssues(baseline, pinned)[0].message)).toContain("已停用");
    // An existing pin on a disabled buddy is attention, never a blocker.
    const stale = { ...baseline, preferences: [{ buddyId: disabled.buddyId, mode: "pin" as const, note: "以前固定" }] };
    expect(blockingIssues(stale, stale)).toEqual([]);
    expect(textOf(attentionIssues(stale)[0].message)).toContain("已停用");
  });

  it("allows a reason-only edit of an existing unavailable pin", () => {
    const baseline = makeDraft(snapshot([worker, retired], {
      preferences: [{ buddyId: retired.buddyId, mode: "pin", note: "旧依据" }],
    }));
    // The mode does not transition into pin, so current legality is not required.
    const reasonOnly = setPreference(baseline, retired.buddyId, "pin", "新依据");
    expect(blockingIssues(baseline, reasonOnly)).toEqual([]);
    const patch = publication(baseline, reasonOnly, "c");
    expect(patch.preferenceChanges).toEqual([
      { buddyId: retired.buddyId, mode: "pin", note: "新依据" },
    ]);
    // The same edit from prefer into pin is a transition and stays blocked.
    const soft = setPreference(baseline, retired.buddyId, "prefer", "旧依据");
    expect(textOf(blockingIssues(soft, setPreference(soft, retired.buddyId, "pin", "旧依据"))[0].message))
      .toContain("无法固定");
  });

  it("allows published complete Router identities while runtime eligibility is temporarily missing", () => {
    const baseline = makeDraft(snapshot([worker, retired, disabled, coder]));
    const select = (buddyId: string) => ({
      ...baseline,
      configuration: { ...baseline.configuration!, routerBuddyIds: [buddyId], routerRetryIntervalSeconds: 600},
    });
    expect(blockingIssues(baseline, select(retired.buddyId))).toEqual([]);
    expect(blockingIssues(baseline, select(disabled.buddyId))).toEqual([]);
    expect(blockingIssues(baseline, select(coder.buddyId))).toEqual([]);
    expect(blockingIssues(baseline, select(worker.buddyId))).toEqual([]);
    expect(blockingIssues(baseline, {
      ...baseline,
      configuration: { ...baseline.configuration!, routerBuddyIds: [] },
    })).toEqual([]);
    expect(textOf(blockingIssues(baseline, select("unknown"))[0].message)).toContain("已不在当前目录中");
  });

  it("saves review mode when the first item is fast-only and the next item supports review", () => {
    const first = { ...coder, capabilities: ["routing:fast"] };
    const baseline = makeDraft(snapshot([first, worker], { configuration: { explorationEvery: 5, routerBuddyIds: [first.buddyId, worker.buddyId], routerRetryIntervalSeconds: 600,
      defaultRoutingMode: "fast", modelResponseWaitSeconds: 60, profileBuddyId: null,
    } }));
    const changed = { ...baseline, configuration: { ...baseline.configuration!, defaultRoutingMode: "review" as const } };
    expect(blockingIssues(baseline, changed)).toEqual([]);
    expect(publication(baseline, changed, "mode").configuration).toEqual({ defaultRoutingMode: "review" });
  });
});

describe("stale settings needing attention", () => {

  it("reports a stale buddy pin while leaving other patches untouched", () => {
    const baseline = makeDraft(snapshot([worker, retired], {
      preferences: [{ buddyId: retired.buddyId, mode: "pin", note: "以前固定" }],
    }));
    const issues = attentionIssues(baseline);
    expect(issues).toHaveLength(1);
    expect(issues[0].buddyId).toBe(retired.buddyId);
    expect(textOf(issues[0].message)).toContain("固定选择");
    expect(textOf(issues[0].message)).toContain("不设");
    expect(blockingIssues(baseline, baseline)).toEqual([]);
  });

  it("is silent when every recorded setting is still legal", () => {
    const baseline = makeDraft(snapshot([worker]));
    expect(attentionIssues(baseline)).toEqual([]);
    expect(decisionAttention(baseline)).toBeNull();
  });

  it("treats a missing decision buddy as needing attention, not as an error", () => {
    const baseline = makeDraft(snapshot([worker], {
      configuration: { explorationEvery: 5, routerBuddyIds: ["gone:model:off"], routerRetryIntervalSeconds: 600, defaultRoutingMode: "review" as const, modelResponseWaitSeconds: 60, profileBuddyId: null},
    }));
    expect(textOf(decisionAttention(baseline)?.message)).toContain("已不在目录中");
    expect(blockingIssues(baseline, baseline)).toEqual([]);
  });
});

describe("the Router retry interval", () => {
  it("blocks an out-of-range interval while every legal value stays publishable", () => {
    const baseline = makeDraft(snapshot([worker]));
    for (const seconds of [0, -5, 2.5, 2147483648, NaN]) {
      const invalid = {
        ...baseline,
        configuration: { ...baseline.configuration!, routerRetryIntervalSeconds: seconds },
      };
      const issues = blockingIssues(baseline, invalid);
      expect(issues).toHaveLength(1);
      expect(textOf(issues[0].message)).toContain("1–2147483647");
    }
    const changed = {
      ...baseline,
      configuration: { ...baseline.configuration!, routerRetryIntervalSeconds: 300 },
    };
    expect(blockingIssues(baseline, changed)).toEqual([]);
    expect(publication(baseline, changed, "i").configuration).toEqual({ routerRetryIntervalSeconds: 300 });
  });
});
