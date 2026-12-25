import { concurrencyGroup, localNode, nodeSnapshotFields, remoteNode } from "../node-fixtures";
import { modelFacts } from "./model-fixtures";
import { act, cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { App } from "../App";
import { ApiError, type ConsoleApi } from "../api";
import type { HarnessHealth, Buddy, Snapshot } from "../types";
import {
  effortCell, foldHandle, level, levelPreference, levelSwitch, listed, modelButton, modelRow, catalogue, pane, search, selectModel,
} from "./page.testing";

/**
 * The parts of the models view that the other files do not reach: its empty
 * states, which row the side column follows, a buddy's own preference,
 * what a session without write access leaves usable, and what the view says
 * while it reads unavailable buddies or when a read or a discovery fails.
 */

const sonnet = { nodeId: "node-local", harness: "claude", provider: "anthropic", model: "claude-sonnet-5" };
const sol = { nodeId: "node-local", harness: "codex", provider: "openai", model: "gpt-6-sol" };
const SONNET = "local / claude / anthropic / claude-sonnet-5";
const SOL = "local / codex / openai / gpt-6-sol";

function buddy(modelService: typeof sonnet, effort: string, extra: Partial<Buddy> = {}): Buddy {
  return { nodeAlias: "local", isLocal: true, effortRank: null,
    buddyId: `${modelService.harness}:${modelService.provider}:${modelService.model}:${effort}`, alias: null, ...modelService, effort,
    available: true, enabled: false, capabilities: [], contextWindow: null, description: "", source: "catalog:fixture", ...extra,
  };
}

function snapshot(extra: Partial<Snapshot> = {}): Snapshot & { harnesses: HarnessHealth[] } {
  const state: Snapshot & { harnesses: HarnessHealth[] } = {
    ...nodeSnapshotFields, csrfToken: "csrf", runtimeIdentity: "fixture-runtime", eventCursor: 0, consoleSession: { id: "fixture-session" },

    configuration: { explorationEvery: 5, routerBuddyIds: [], routerRetryIntervalSeconds: 600, defaultRoutingMode: "review", modelResponseWaitSeconds: 60, profileBuddyId: null },
    buddies: [buddy(sonnet, "medium", { enabled: true }), buddy(sonnet, "high"), buddy(sol, "medium"), buddy(sol, "low")],
    preferences: [], models: [], modelCorrespondences: [], decisions: [],
    tasks: { pendingCount: 0 }, capabilities: {},
    harnesses: [
      { harness: "claude", status: "ready", revision: 1, manualPath: null, permissionsVerifiedVersion: null },
      { harness: "codex", status: "ready", revision: 1, manualPath: null, permissionsVerifiedVersion: null },
    ],
    ...extra,
  };
  return { ...state, ...modelFacts(state.buddies) };
}

type Reply = (params: Record<string, any>) => unknown;

function fixture(state: Snapshot = snapshot(), replies: Record<string, Reply> = {}) {
  const published: Record<string, any>[] = [];

  const command = vi.fn(async (operation: string, params: Record<string, any>) => {
    if (replies[operation]) return replies[operation](params);

    if (operation === "user_policy_publish") { published.push(params); return { published: true,}; }
    throw new Error(`Unexpected command: ${operation}`);
  });
  const api = {
    snapshot: vi.fn(async () => structuredClone(state)), command, task: vi.fn(),
    tasks: vi.fn(async () => ({ runs: [], total: 0, nextCursor: null })),
    macroTasks: vi.fn(async () => ({ groups: [], totals: { all: 0, active: 0, host: 0, review: 0 }, defaults: { firstLimit: 5, groupLimit: 20 }, cursor: 0, changed: false })),
  } as unknown as ConsoleApi;
  return { api, command, published };
}

function open(f: ReturnType<typeof fixture>) {
  window.location.hash = "#buddies/models";
  render(<App suppliedApi={f.api} />);
}

/** One page of retained rows, as `buddy_list` returns it. */
function page(buddies: Buddy[], _state: Snapshot) {
  return { buddies, preferences: [], ...modelFacts(buddies), nextCursor: null };
}

afterEach(() => {
  cleanup();
  window.localStorage.clear();
  vi.restoreAllMocks();
  window.location.hash = "";
});

describe("an empty catalogue", () => {
  it("says that there are no models yet and how to find some, and opens no drawer", async () => {
    const f = fixture(snapshot({ buddies: [] }));
    open(f);
    await listed(0, 0);
    expect(screen.getByText("暂无模型")).toBeTruthy();
    expect(screen.getByText("使用“发现模型”查找本机 harness 可用的模型。")).toBeTruthy();
    expect(document.querySelector("[data-slot=model-drawer]")).toBeNull();
    expect(catalogue()).toBeTruthy();
  });

  it("says that nothing matches when a search or a filter leaves no row", async () => {
    const f = fixture();
    const user = userEvent.setup();
    open(f);
    await listed(1, 4);
    await user.type(search(), "no-such-model");
    await listed(0, 0);
    expect(screen.getByText("没有匹配的模型")).toBeTruthy();
    expect(screen.getByText("更换搜索词或清除筛选。")).toBeTruthy();
    expect(screen.queryByText("暂无模型")).toBeNull();
    expect(document.querySelector("[data-slot=model-drawer]")).toBeNull();
  });
});

describe("the harness sections", () => {
  it("keeps an unavailable harness, its state and account when filters hide every model", async () => {
    const state = snapshot();
    state.buddies = state.buddies.map(entry => entry.harness === "claude"
      ? { ...entry, available: false, unavailableReason: { code: "harness.probe-failed", params: {} } } : entry);
    state.harnesses[0] = { ...state.harnesses[0], status: "login-required" };
    const f = fixture(state, { buddy_list: () => page(state.buddies.filter(entry => !entry.available), state) });
    const user = userEvent.setup();
    open(f);
    await listed(0, 2);
    const section = within(catalogue()).getByRole("region", { name: "Claude Code" });
    const header = within(section.querySelector<HTMLElement>("[data-slot=harness-header]")!);
    expect(document.querySelector("[data-slot=harness-section]:last-of-type")).toBe(section);
    expect(header.getByText("未登录")).toBeTruthy();
    expect(within(section).getByText("anthropic")).toBeTruthy();
    expect(foldHandle("Claude Code").getAttribute("aria-expanded")).toBe("false");
    expect(section.textContent).toContain("1 个模型");
    expect(section.textContent).toContain("启用 1 / 2");
    expect(section.querySelector("[data-slot=model-row]")).toBeNull();
    expect(document.querySelector('[data-slot="harness-details"][aria-label="Claude Code 设置"]')).toBeTruthy();
    await user.type(search(), "no-such-model");
    await listed(0, 0);
    expect(within(catalogue()).getByRole("region", { name: "Claude Code" })).toBe(section);
    expect(document.querySelector('[data-slot="harness-details"][aria-label="Claude Code 设置"]')).toBeTruthy();
    await user.clear(search());
    await user.click(screen.getByRole("checkbox", { name: "仅显示已启用" }));
    await listed(0, 0);
    expect(header.getByText("未登录")).toBeTruthy();
    expect(f.command).not.toHaveBeenCalled();
    await user.click(screen.getByRole("checkbox", { name: /^显示不可用/ }));
    await listed(1, 2);
    expect(foldHandle("Claude Code").getAttribute("aria-expanded")).toBe("false");
    await user.click(foldHandle("Claude Code"));
    expect(modelButton(SONNET)).toBeTruthy();
    expect(f.command.mock.calls.every(([operation]) => operation === "buddy_list")).toBe(true);
  });
});

describe("the selected model", () => {
  it("opens no model until chosen and restores that drawer after filtering or folding", async () => {
    const f = fixture();
    const user = userEvent.setup();
    open(f);
    await listed(1, 4);
    expect(document.querySelector("[data-slot=model-drawer]")).toBeNull();
    await selectModel(user, SOL, "Codex");
    expect(modelRow(SOL).querySelector("[data-slot=disclosure]")).toBeNull();
    const controls = modelButton(SOL).getAttribute("aria-controls");
    expect(controls).toBeTruthy();
    expect(document.getElementById(controls!)?.getAttribute("data-slot")).toBe("collapsible-content");
    await user.type(search(), "claude");
    expect(document.querySelector("[data-slot=model-drawer]")).toBeNull();
    await user.clear(search());
    await waitFor(() => pane(SOL));
    expect(modelButton(SOL).getAttribute("aria-expanded")).toBe("true");
    await user.click(foldHandle("Codex"));
    expect(document.querySelector("[data-slot=model-drawer]")).toBeNull();
    await user.click(foldHandle("Codex"));
    await waitFor(() => pane(SOL));
    await user.click(modelButton(SOL));
    expect(document.querySelector("[data-slot=model-drawer]")).toBeNull();
  });
  it("links the catalog row and drawer to the owning concurrency group and supports in-place group controls", async () => {
    const group = concurrencyGroup("subscription", { name: "Shared subscription", active: 1,
      members: [{ ...sonnet, nodeAlias: "local", enabledEffortCount: 1 }, { ...sol, nodeAlias: "local", enabledEffortCount: 0 }] });
    const user = userEvent.setup();
    open(fixture(snapshot({ concurrencyGroups: [group] })));
    await listed(1, 4);
    const row = within(modelRow(SONNET));
    expect(row.getByRole("meter").getAttribute("aria-valuetext")).toBe("占用 1 / 2");
    expect(row.getByRole("link", { name: group.name }).getAttribute("href")).toBe("#buddies/limits/concurrency/subscription");
    await selectModel(user, SONNET, "Claude Code");
    const drawer = within(pane());
    expect(drawer.getByText("2 个服务 · 共享")).toBeTruthy();
    expect(drawer.getByRole("spinbutton", { name: "并发上限" }).getAttribute("placeholder")).toBe("2");
    await user.click(drawer.getByRole("button", { name: "切换并发组" }));
    await user.click(await screen.findByRole("link", { name: "在并发与冷却中管理" }));
    const panel = await screen.findByRole("region", { name: group.name });
    await waitFor(() => expect(panel).toBe(document.activeElement));
  });
});

describe("removal eligibility", () => {
  it("offers no removal for available, pending, or harness-offline buddies", async () => {
    const state = snapshot({ buddies: [
      buddy(sonnet, "medium", { enabled: true }),
      buddy(sonnet, "high", { catalogStatus: "pending" }),
      buddy(sol, "medium", { available: false, unavailableReason: { code: "harness.probe-failed", params: {} } }),
    ] });
    state.harnesses[1] = { ...state.harnesses[1], status: "login-required" };
    const user = userEvent.setup();
    const f = fixture(state, { buddy_list: () => page(state.buddies, state) });
    open(f);
    await listed(1, 3);
    await selectModel(user, SONNET, "Claude Code");
    expect(within(pane()).queryByRole("button", { name: /^移除/ })).toBeNull();
    await user.click(effortCell("high"));
    expect(within(pane()).queryByRole("button", { name: /^移除/ })).toBeNull();
    await user.click(screen.getByRole("checkbox", { name: /^显示不可用/ }));
    await selectModel(user, SOL, "Codex");
    expect(within(pane()).queryByRole("button", { name: /^移除/ })).toBeNull();
  });
});

describe("a buddy's own preference", () => {
  it("keeps the model row free of preference controls and retains a buddy control", async () => {
    const f = fixture();
    const user = userEvent.setup();
    open(f);
    await listed(1, 4);
    await selectModel(user, SOL, "Codex");
    expect(within(pane()).queryByRole("radiogroup", { name: "默认偏好" })).toBeNull();
    await user.click(effortCell("medium"));
    expect(within(levelPreference("medium")).getByRole("radio", { name: "不设" })).toBeTruthy();
    const pin = within(levelPreference("medium")).getByRole("radio", { name: "固定" });
    expect(pin.getAttribute("aria-disabled")).toBe("true");
    await user.click(levelSwitch("medium"));
    expect(pin.hasAttribute("aria-disabled")).toBe(false);
    await user.click(within(levelPreference("medium")).getByRole("radio", { name: "优先" }));
    await user.type(within(level("medium")).getByRole("textbox", { name: "medium 的偏好理由" }), "机械改动");
    await user.click(screen.getByRole("button", { name: "保存" }));
    await screen.findByText("设置已保存");
    expect(f.published[0].preferenceChanges).toEqual([{ buddyId: "codex:openai:gpt-6-sol:medium", mode: "prefer", note: "机械改动" }]);
    expect(f.published[0]).not.toHaveProperty("familyPreferenceChanges");
  });
});

describe("a session that cannot write", () => {
  it("shows settings without applying changes", async () => {
    const f = fixture(snapshot({ consoleSession: undefined as unknown as Snapshot["consoleSession"] }));
    const user = userEvent.setup();
    open(f);
    await listed(1, 4);
    await selectModel(user, SONNET, "Claude Code");
    const lock = levelSwitch("medium");
    expect(lock.getAttribute("aria-checked")).toBe("true");
    expect(lock.getAttribute("aria-disabled")).toBe("true");
    await user.click(lock);
    expect(levelSwitch("medium").getAttribute("aria-checked")).toBe("true");
    expect(within(levelPreference("medium")).getAllByRole("radio").every(radio => radio.getAttribute("aria-disabled") === "true")).toBe(true);
    expect(screen.queryByRole("region", { name: "未保存的修改" })).toBeNull();
    expect(f.command).not.toHaveBeenCalled();
  });
});

describe("what the view says about its own reads", () => {
  const retired = buddy({ nodeId: "node-local", harness: "claude", provider: "anthropic", model: "claude-old" }, "high", { available: false, unavailableReason: { code: "catalog.native-unavailable", params: {} } });

  it("says that it is reading unavailable buddies, and shows them when the read ends", async () => {
    const state = snapshot({ unavailableBuddyCount: 1 });
    let finish!: (value: unknown) => void;
    const f = fixture(state, { buddy_list: () => new Promise(resolve => { finish = resolve; }) });
    const user = userEvent.setup();
    open(f);
    await listed(1, 4);
    await user.click(screen.getByRole("checkbox", { name: "显示不可用 1" }));
    expect(await screen.findByText("正在读取不可用的 buddy")).toBeTruthy();
    finish(page([...state.buddies, retired], state));
    await listed(1, 5);
    expect(screen.queryByText("正在读取不可用的 buddy")).toBeNull();
  });

  it("reports a failed read as a failure with a retry, and reads again only when asked", async () => {
    const state = snapshot({ unavailableBuddyCount: 1 });
    let attempt = 0;
    const f = fixture(state, { buddy_list: () => {
      attempt += 1;
      if (attempt === 1) throw new ApiError("NETWORK", "读取不可用的 buddy 失败");
      return page([...state.buddies, retired], state);
    } });
    const user = userEvent.setup();
    open(f);
    await listed(1, 4);
    await user.click(screen.getByRole("checkbox", { name: "显示不可用 1" }));
    const failure = await screen.findByRole("alert");
    expect(failure.textContent).toContain("读取不可用的 buddy 失败");
    // The rows already on screen stay; nothing is retried behind the user's back.
    await listed(1, 4);
    await new Promise(resolve => setTimeout(resolve, 400));
    expect(attempt).toBe(1);
    await user.click(within(failure).getByRole("button", { name: "重试" }));
    await listed(1, 5);
    expect(screen.queryByRole("alert")).toBeNull();
    expect(attempt).toBe(2);
  });

  it("says where the list of unavailable buddies was cut", async () => {
    const state = snapshot({ unavailableBuddyCount: 700 });
    const many = Array.from({ length: 600 }, (_, index) => buddy({ nodeId: "node-local", harness: "claude", provider: "anthropic", model: "claude-old" }, `e${index}`,
      { available: false, unavailableReason: { code: "catalog.native-unavailable", params: {} } }));
    const f = fixture(state, { buddy_list: () => ({ ...page(many, state), nextCursor: "more" }) });
    const user = userEvent.setup();
    open(f);
    await listed(1, 4);
    expect(screen.queryByText(/只显示前/)).toBeNull();
    await user.click(screen.getByRole("checkbox", { name: "显示不可用 700" }));
    expect(await screen.findByText("只显示前 600 个不可用的 buddy；更早的请用搜索查找。")).toBeTruthy();
    // The cut is a hard stop: one bounded read, no further page.
    expect(f.command.mock.calls.filter(([operation]) => operation === "buddy_list")).toHaveLength(1);
  });

  it("says why the discovery button is closed while a discovery is under way, on the same button", async () => {
    let finish!: () => void;
    const f = fixture(snapshot(), { model_catalog_refresh: () => new Promise<void>(resolve => { finish = resolve; }) });
    const user = userEvent.setup();
    open(f);
    await listed(1, 4);
    const discover = screen.getByRole("button", { name: "发现模型" });
    expect(discover.getAttribute("aria-description")).toBeNull();
    await user.click(discover);
    await waitFor(() => expect(discover.getAttribute("aria-disabled")).toBe("true"));
    expect(screen.getByRole("button", { name: "发现模型" })).toBe(discover);
    expect(discover.getAttribute("aria-description")).toBe("发现进行中");
    await act(async () => { finish(); });
    await waitFor(() => expect(discover.hasAttribute("aria-disabled")).toBe(false));
    expect(discover.getAttribute("aria-description")).toBeNull();
  });

  it("reports a failed discovery as a failure and leaves the catalogue and the button usable", async () => {
    let attempt = 0;
    const f = fixture(snapshot(), { model_catalog_refresh: () => {
      attempt += 1;
      throw new ApiError("NETWORK", "发现模型失败");
    } });
    const user = userEvent.setup();
    open(f);
    await listed(1, 4);
    const discover = screen.getByRole("button", { name: "发现模型" });
    expect(discover.hasAttribute("aria-disabled")).toBe(false);
    await user.click(discover);
    expect((await screen.findByRole("alert")).textContent).toBe("发现模型失败");
    await listed(1, 4);
    expect(discover.hasAttribute("aria-disabled")).toBe(false);
    await user.click(discover);
    await waitFor(() => expect(attempt).toBe(2));
  });
});

describe("the inline model drawer", () => {
  it("chooses the first enabled effort, and selecting another never toggles it", async () => {
    const f = fixture();
    const user = userEvent.setup();
    open(f);
    await listed(1, 4);
    await selectModel(user, SONNET, "Claude Code");
    expect(effortCell("medium").getAttribute("aria-pressed")).toBe("true");
    await user.click(effortCell("high"));
    expect(effortCell("high").getAttribute("aria-pressed")).toBe("true");
    expect(levelSwitch("high").getAttribute("aria-checked")).toBe("false");
    expect(within(pane()).queryByRole("group", { name: "medium" })).toBeNull();
    expect(within(pane()).queryByText("local / claude / anthropic / claude-sonnet-5 /", { exact: false })).toBeNull();
    expect(within(level("high")).getByText("计入评价")).toBeTruthy();
    expect(screen.queryByRole("region", { name: "未保存的修改" })).toBeNull();
    expect(f.command).not.toHaveBeenCalled();
  });

  it("chooses the first effort when none is enabled and opens only one model", async () => {
    const f = fixture();
    const user = userEvent.setup();
    open(f);
    await listed(1, 4);
    await selectModel(user, SOL, "Codex");
    expect(effortCell("low").getAttribute("aria-pressed")).toBe("true");
    await selectModel(user, SONNET, "Claude Code");
    expect(document.querySelectorAll("[data-slot=model-drawer]")).toHaveLength(1);
    expect(modelButton(SOL).getAttribute("aria-expanded")).toBe("false");
  });

  it("marks edited settings and the effort cell outside field labels and carries marks to a closed row", async () => {
    const f = fixture();
    const user = userEvent.setup();
    open(f);
    await listed(1, 4);
    await selectModel(user, SONNET, "Claude Code");
    await user.click(levelSwitch("medium"));
    expect(within(effortCell("medium")).getByRole("img", { name: "未保存" })).toBeTruthy();
    expect(within(pane()).getAllByRole("img", { name: "未保存" }).every(mark => mark.closest("label") === null)).toBe(true);
    await user.click(modelButton(SONNET));
    expect(within(modelRow(SONNET)).getByRole("img", { name: "未保存" })).toBeTruthy();
  });
});

describe("inherited preference changes", () => {
  it("marks changed effective preferences on the effort strip and closed model row", async () => {
    const f = fixture();
    const user = userEvent.setup();
    open(f);
    await listed(1, 4);
    await selectModel(user, SONNET, "Claude Code");
    await user.click(within(levelPreference("medium")).getByRole("radio", { name: "优先" }));
    expect(within(effortCell("medium")).getByLabelText("优先", { exact: true }).getAttribute("data-preference")).toBe("prefer");
    expect(within(effortCell("medium")).getByRole("img", { name: "未保存" })).toBeTruthy();
    await user.click(modelButton(SONNET));
    expect(within(modelRow(SONNET)).getByRole("img", { name: "未保存" })).toBeTruthy();
    expect(within(modelRow(SONNET)).getByLabelText("优先", { exact: true })).toBeTruthy();
  });
});

describe("keyboard catalogue handles", () => {
  it("opens and closes the row and selects an effort through the keyboard", async () => {
    const f = fixture();
    const user = userEvent.setup();
    open(f);
    await listed(1, 4);
    modelButton(SONNET).focus();
    await user.keyboard("{Enter}");
    expect(modelButton(SONNET).getAttribute("aria-expanded")).toBe("true");
    effortCell("high").focus();
    await user.keyboard(" ");
    expect(effortCell("high").getAttribute("aria-pressed")).toBe("true");
    expect(levelSwitch("high").getAttribute("aria-checked")).toBe("false");
    modelButton(SONNET).focus();
    await user.keyboard(" ");
    expect(modelButton(SONNET).getAttribute("aria-expanded")).toBe("false");
    expect(document.querySelector("[data-slot=model-drawer]")).toBeNull();
    expect(f.command).not.toHaveBeenCalled();
  });
});

describe("model-keyed evaluation links", () => {
  const statistics = {
    overall: { samples: 4, successes: 3, failures: 1, firstPasses: 2, reworkRounds: 1,
      firstPassRate: 0.5, failureRate: 0.25, medianDeliverySeconds: null,
      usage: { samples: 0, medianInputTokens: null, medianCachedInputTokens: null, medianOutputTokens: null } },
    byDomain: {}, byDomainTaskType: {}, infrastructureFailures: [],
  };

  it("uses each provider's current correspondence and matches harness and effort", async () => {
    const partner = { ...sol, provider: "partner" };
    const state = snapshot({ buddies: [buddy(sol, "medium", { enabled: true }), buddy(partner, "medium", { enabled: true })] });
    state.modelCorrespondences = state.modelCorrespondences.map(entry => ({ ...entry,
      modelId: entry.provider === "openai" ? "current-generation" : "partner-generation" }));
    state.models = state.modelCorrespondences.map(entry => ({ modelId: entry.modelId,
      displayName: entry.modelId, names: [entry], profile: null, latestProfileRun: null }));
    // Recorded names include the same service in an old generation; only its
    // current correspondence decides which kind the catalogue displays.
    state.kindEvaluations = [
      { harness: "codex", modelId: sol.model, effort: "medium", modelDisplayName: "Old generation",
        modelNames: [sol], previousGroups: [], statistics, summary: { text: "Old evaluation" } },
      { harness: "claude", modelId: "current-generation", effort: "medium", modelDisplayName: "Other harness",
        modelNames: [sol], previousGroups: [], statistics, summary: { text: "Wrong harness" } },
      { harness: "codex", modelId: "current-generation", effort: "high", modelDisplayName: "Other effort",
        modelNames: [sol], previousGroups: [], statistics, summary: { text: "Wrong effort" } },
      { harness: "codex", modelId: "current-generation", effort: "medium", modelDisplayName: "Current model",
        modelNames: [{ ...sol, model: "upstream-alias" }], previousGroups: [], statistics: { ...statistics, overall: { ...statistics.overall, samples: 30 }, infrastructureFailures: [{ provider: "openai", count: 2, lastAt: null }] }, summary: { text: "Current evaluation" } },
      { harness: "codex", modelId: "partner-generation", effort: "medium", modelDisplayName: "Partner model",
        modelNames: [partner], previousGroups: [], statistics, summary: { text: "Partner evaluation" } },
    ];
    const user = userEvent.setup();
    open(fixture(state));
    await listed(2, 2);
    await selectModel(user, SOL, "Codex");
    expect(pane().querySelector("[data-slot=buddy-samples]")!.textContent).toBe("30 次");
    expect(pane().querySelector("[data-slot=buddy-infrastructure-failures]")).toBeNull();
    const currentLink = within(pane()).getByRole("link", { name: "30 次" });
    expect(currentLink.getAttribute("href")).toBe("#buddies/evaluation/codex/current-generation/medium");
    await user.click(currentLink);
    expect(window.location.hash).toBe(currentLink.getAttribute("href"));
    const detail = document.querySelector<HTMLElement>("[data-slot=evaluation-detail]")!;
    expect(within(detail).getByText("Current evaluation")).toBeTruthy();
    expect(within(detail).getByRole("heading", { name: "codex / Current model / medium" })).toBeTruthy();
    for (const text of ["Old evaluation", "Wrong harness", "Wrong effort", "Partner evaluation"]) {
      expect(within(detail).queryByText(text)).toBeNull();
    }
    await user.click(screen.getByRole("link", { name: "模型" }));
    await selectModel(user, "local / codex / partner / gpt-6-sol", "Codex");
    expect(pane().querySelector("[data-slot=buddy-samples]")!.textContent).toBe("4 次");
    expect(pane().querySelector("[data-slot=buddy-infrastructure-failures]")).toBeNull();
    const partnerLink = within(pane()).getByRole("link", { name: "4 次" });
    expect(partnerLink.getAttribute("href")).toBe("#buddies/evaluation/codex/partner-generation/medium");
    await user.click(partnerLink);
    expect(within(document.querySelector<HTMLElement>("[data-slot=evaluation-detail]")!).getByText("Partner evaluation")).toBeTruthy();
    expect(within(document.querySelector<HTMLElement>("[data-slot=evaluation-detail]")!).queryByText("Current evaluation")).toBeNull();
  });

  it("shows no evaluation when a service has no current correspondence", async () => {
    const state = snapshot({ buddies: [buddy(sol, "medium", { enabled: true })] });
    state.modelCorrespondences = [];
    state.kindEvaluations = [{ harness: "codex", modelId: sol.model, effort: "medium",
      modelDisplayName: "Previously mapped model", modelNames: [sol], previousGroups: [], statistics,
      summary: { text: "Previous evaluation" } }];
    const user = userEvent.setup();
    open(fixture(state));
    await listed(1, 1);
    await selectModel(user, SOL, "Codex");
    expect(pane().querySelector("[data-slot=buddy-samples]")!.textContent).toBe("—");
    expect(within(pane()).queryByRole("link", { name: "0" })).toBeNull();
    await user.click(screen.getByRole("link", { name: "评价" }));
    expect(within(document.querySelector<HTMLElement>("[data-slot=evaluation-detail]")!).queryByText("Previous evaluation")).toBeNull();
  });
});

it("scopes catalog rows and retained-history reads to the chosen execution node, and auto-reveals unconfigured nodes", async () => {
  const state = snapshot({ executionNodes: [localNode, remoteNode], unavailableBuddyCount: 1,
    buddies: [buddy(sonnet, "medium", { enabled: true }), buddy(sol, "medium", {
      buddyId: "remote-sol", enabled: false, nodeId: remoteNode.nodeId, nodeAlias: remoteNode.alias, isLocal: false,
    })],
  });
  const f = fixture(state, { buddy_list: () => page([], state) });
  const user = userEvent.setup();
  open(f);
  const trigger = await screen.findByRole("button", { name: "执行节点范围: local" });
  expect(screen.getByRole("button", { name: SONNET })).toBeTruthy();
  const remoteName = "Windows lab / codex / openai / gpt-6-sol";
  expect(screen.queryByRole("button", { name: remoteName })).toBeNull();
  // Enable "Enabled only" on local, then switch to an unconfigured remote node.
  await user.click(screen.getByRole("checkbox", { name: "仅显示已启用" }));
  expect(screen.getByRole("checkbox", { name: "仅显示已启用" }).getAttribute("data-state")).toBe("checked");

  await user.click(trigger);
  const remoteOption = screen.getByRole("option", { name: new RegExp(remoteNode.alias) });
  await user.click(remoteOption);
  expect(screen.getByRole("button", { name: `执行节点范围: ${remoteNode.alias}` })).toBeTruthy();
  expect(screen.queryByRole("button", { name: SONNET })).toBeNull();
  // Auto-disables Enabled only for the unconfigured node, shows notice, and unfolds its ready harness.
  expect(screen.getByRole("checkbox", { name: "仅显示已启用" }).getAttribute("data-state")).toBe("unchecked");
  expect(document.querySelector('[data-slot="node-unconfigured-notice"]')?.textContent).toContain(remoteNode.alias);
  expect(screen.getByRole("button", { name: remoteName })).toBeTruthy();

  await user.click(screen.getByRole("checkbox", { name: "显示不可用" }));
  await waitFor(() => expect(f.command).toHaveBeenCalledWith("buddy_list", expect.objectContaining({ nodeId: remoteNode.nodeId }), "csrf"));

  // Switching back to the configured local node restores the saved Enabled only preference.
  await user.click(screen.getByRole("button", { name: `执行节点范围: ${remoteNode.alias}` }));
  await user.click(screen.getByRole("option", { name: /\blocal\b/ }));
  expect(screen.getByRole("checkbox", { name: "仅显示已启用" }).getAttribute("data-state")).toBe("checked");
  expect(screen.getByRole("button", { name: SONNET })).toBeTruthy();
});
