import { afterEach, describe, expect, it } from "vitest";
import i18n from "i18next";
import { workflowOwnerText } from "./actor";
import {
  MODEL_SERVICE_CONCURRENCY_DEFAULT,
  concurrencyEntryFor,
  concurrencyLimit,
  modelServices,
  preferredVariant,
  taskProject,
} from "./console-data";
import type { Preference, Buddy, Task } from "./types";

const buddy = (buddyId: string, harness: string, provider: string, effort: string,
  effortRank: number | null = null): Buddy => ({
  nodeId: "node-local", nodeAlias: "local", isLocal: true, buddyId, harness, provider, model: "shared-model", effort, effortRank, alias: null, available: true,
  enabled: true, capabilities: [], contextWindow: null, source: "fixture", description: "",
});

afterEach(async () => { await i18n.changeLanguage("zh"); });

describe("console grouping and recorded attribution", () => {
  it("reads Host and Lead ownership from the recorded lineage", async () => {
    const task = { lineage: { rootLeadRunId: "root-lead",
      leadOwnership: { leadRunId: "direct-lead" } } } as unknown as Task;
    expect(workflowOwnerText(task)).toBe("Lead · direct-lead");
    task.lineage!.leadOwnership = null;
    expect(workflowOwnerText(task)).toBe("Lead · root-lead");
    await i18n.changeLanguage("en");
    expect(workflowOwnerText({} as Task)).toBe("Host");
    expect(workflowOwnerText({ lineage: { rootLeadRunId: "lead-run" } } as Task)).toBe("Lead · lead-run");
  });
  it("orders each model's efforts by its native catalog rank, then puts unranked efforts last by name", () => {
    const native = [
      { effort: "max", effortRank: 0 },
      { effort: "turbo", effortRank: null },
      { effort: "low", effortRank: 2 },
      { effort: "default", effortRank: null },
      { effort: "high", effortRank: 1 },
    ];
    expect(modelServices(native.map(({ effort, effortRank }) =>
      buddy(effort, "codex", "provider", effort, effortRank)))[0]
      .buddies.map(item => item.effort)).toEqual(["max", "high", "low", "default", "turbo"]);
  });

  it("groups efforts within a node, harness and provider", () => {
    const groupedServices = modelServices([buddy("dsh-low", "dsh", "provider-a", "low"),
      buddy("dsh-high", "dsh", "provider-a", "high"), buddy("other-provider", "dsh", "provider-b", "high"),
      buddy("other-harness", "zcode", "provider-a", "high"),
      { ...buddy("other-node", "dsh", "provider-a", "high"), nodeId: "node-other", nodeAlias: "Workshop", isLocal: false }]);
    expect(groupedServices).toHaveLength(4);
    expect(groupedServices.every(group => group.name === "shared-model")).toBe(true);
    expect(groupedServices.map(f => f.buddies.map(p => p.buddyId).sort()).sort()).toEqual([
      ["dsh-high", "dsh-low"], ["other-harness"], ["other-node"], ["other-provider"],
    ].sort());
  });

  it("prefers an available variant when the model service also holds a retired one", () => {
    const retiredEnabled = { ...buddy("retired", "dsh", "provider-a", "max"), available: false, enabled: true };
    const availableDisabled = { ...buddy("available", "dsh", "provider-a", "low"), enabled: false };
    const modelService = modelServices([retiredEnabled, availableDisabled])[0];
    // Inspecting the model service never lands on a retired variant while one is listed.
    expect(preferredVariant(modelService, []).buddyId).toBe("available");
    expect(preferredVariant(modelService, [{ buddyId: "retired", mode: "prefer", note: "历史" } as Preference]).buddyId)
      .toBe("available");
    // When every variant is retired, an enabled variant still wins over a disabled one.
    const allRetired = modelServices([retiredEnabled, { ...availableDisabled, available: false }])[0];
    expect(preferredVariant(allRetired, [{ buddyId: "available", mode: "prefer", note: "历史" } as Preference]).buddyId)
      .toBe("retired");
  });

  it("selects the preferred buddy from the native effort order without changing that order", () => {
    const modelService = modelServices([
      buddy("high", "codex", "openai", "high", 1),
      buddy("low", "codex", "openai", "low", 0),
    ])[0];
    expect(modelService.buddies.map(row => row.buddyId)).toEqual(["low", "high"]);
    expect(preferredVariant(modelService, [{ buddyId: "high", mode: "prefer", note: "coding" }]).buddyId).toBe("high");
    expect(preferredVariant(modelService, []).buddyId).toBe("low");
  });

  it("uses backend source metadata and never guesses a project or Host from execution cwd or owner", () => {
    const task = { runId: "micro-task", cwd: "/runtime/worktrees/generated", owner: "worker:guess" } as unknown as Task;
    expect(taskProject(task)).toBeNull();
    expect(workflowOwnerText(task)).toBe("Host");
    task.lineage = { kind: "micro-task",
      parentRunId: null, rootRunId: task.runId, rootLeadRunId: null, routingTask: null,
      project: { kind: "git", id: "repo-id", path: "/source/project", label: "Project" }, buddy: null };
    expect(taskProject(task)).toEqual(task.lineage.project);
    expect(workflowOwnerText(task)).toBe("Host");
  });
});

describe("shared model concurrency", () => {
  it("accepts positive safe integer limits and defaults to 2", () => {
    expect(MODEL_SERVICE_CONCURRENCY_DEFAULT).toBe(2);
    expect(concurrencyLimit(1)).toBe(1);
    expect(concurrencyLimit(32)).toBe(32);
    expect(concurrencyLimit(33)).toBe(33);
    expect(concurrencyLimit(Number.MAX_SAFE_INTEGER)).toBe(Number.MAX_SAFE_INTEGER);
    for (const invalid of [0, Number.MAX_SAFE_INTEGER + 1, -2, 2.5, "4", null, undefined]) {
      expect(concurrencyLimit(invalid)).toBeNull();
    }
  });

  it("finds a model service entry by its node, harness, provider and model, ignoring effort", () => {
    const entries = [
      { nodeId: "node-local", harness: "dsh", provider: "p", model: "m", limit: 2, active: 1 },
      { nodeId: "node-local", harness: "dsh", provider: "p", model: "other", limit: 3, active: 0 },
    ];
    const withEffort = { nodeId: "node-local", harness: "dsh", provider: "p", model: "m", effort: "high" };
    expect(concurrencyEntryFor(entries, withEffort)).toBe(entries[0]);
    expect(concurrencyEntryFor(entries, { nodeId: "node-local", harness: "zcode", provider: "p", model: "m" })).toBeNull();
    expect(concurrencyEntryFor(entries, { nodeId: "node-local", harness: "dsh", provider: "q", model: "m" })).toBeNull();
    expect(concurrencyEntryFor(entries, { ...withEffort, nodeId: "node-other" })).toBeNull();
    expect(concurrencyEntryFor(undefined, withEffort)).toBeNull();
  });
});
