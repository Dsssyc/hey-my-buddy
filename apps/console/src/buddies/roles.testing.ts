import { nodeSnapshotFields } from "../node-fixtures";
import { modelFacts } from "./model-fixtures";
import { render, screen, waitFor, within } from "@testing-library/react";
import type userEvent from "@testing-library/user-event";
import { createElement } from "react";
import { expect, vi } from "vitest";
import { App } from "../App";
import type { ConsoleApi, HarnessHealth } from "../api";
import type { Configuration, Buddy, RoutingHealth, Snapshot, ConsoleSession } from "../types";

/**
 * How the tests build the roles view's world and find things in it. They read
 * what a user reads: the section by its name, a line of the list by the four
 * parts of its buddy, a button by what it does to that buddy.
 */
type User = ReturnType<typeof userEvent.setup>;

export const FLASH_ID = "dsh:deepseek-official:deepseek-flash:max";
export const MEDIUM_ID = "claude:anthropic:claude-sonnet-5:medium";
export const HIGH_ID = "claude:anthropic:claude-sonnet-5:high";
export const SOL_ID = "codex:openai:gpt-6-sol:medium";
export const GLM_ID = "zcode:zhipu:glm-5:default";
export const PENDING_ID = "claude:anthropic:claude-haiku-4:low";
export const FLASH = "local / dsh / deepseek-official / deepseek-flash / max";
export const MEDIUM = "local / claude / anthropic / claude-sonnet-5 / medium";
export const HIGH = "local / claude / anthropic / claude-sonnet-5 / high";
export const SOL = "local / codex / openai / gpt-6-sol / medium";
export const GLM = "local / zcode / zhipu / glm-5 / default";
export const PENDING = "local / claude / anthropic / claude-haiku-4 / low";

function buddy(buddyId: string, capabilities: string[], extra: Partial<Buddy> = {}): Buddy {
  const [harness, provider, model, effort] = buddyId.split(":");
  return { nodeId: "node-local", nodeAlias: "local", isLocal: true, effortRank: null, buddyId, alias: null, harness, provider, model, effort, available: true, enabled: true,
    capabilities, contextWindow: null, description: "", source: "catalog:fixture", ...extra };
}

/**
 * A catalogue with one buddy of each kind: two that can route in both modes (one
 * of them off), one that can only route fast, one whose harness cannot route
 * at all, one that is gone and one whose model is waiting to be confirmed.
 */
export function buddies(): Buddy[] {
  const routes = ["execution:claude", "routing:fast", "decision"];
  return [
    buddy(MEDIUM_ID, routes),
    buddy(HIGH_ID, routes, { enabled: false }),
    buddy(FLASH_ID, ["execution:dsh", "routing:fast"]),
    buddy(SOL_ID, ["execution:codex"]),
    buddy(GLM_ID, ["execution:zcode", "decision"], { available: false, unavailableReason: { code: "harness.not-found", params: {} } }),
    buddy(PENDING_ID, routes, { catalogStatus: "pending", pendingSince: "2026-09-29T08:00:00.000Z" }),
  ];
}

/** Health facts of a window that went well; `routers` and the rest are given by the test. */
export function health(extra: Partial<RoutingHealth> = {}): RoutingHealth {
  return {
    windowSize: 20, sampleCount: 5, failureCount: 0, consecutiveFailures: 0,
    abstentionCount: 0, cancelledCount: 0,
    lastSuccessAt: "2026-09-27T07:00:00.000Z", lastSuccessDecisionId: null, recentFailures: [],
    ...extra,
  };
}

export type RolesOptions = {
  routers?: string[];
  configuration?: Partial<Configuration> | null;
  routingHealth?: RoutingHealth;
  sessionPresent?: boolean;
  extra?: Partial<Snapshot>;
};

const harnesses: HarnessHealth[] = ["claude", "codex", "dsh", "zcode"].map(harness =>
  ({ harness, status: "ready", revision: 1, manualPath: null, permissionsVerifiedVersion: null, checkedAt: "2026-09-29T09:30:00.000Z", candidates: [] }) as HarnessHealth);

export function snapshot({ routers = [], configuration = {}, routingHealth, sessionPresent = true, extra = {} }: RolesOptions = {}): Snapshot & { harnesses: HarnessHealth[] } {
  return {
    ...nodeSnapshotFields, csrfToken: "csrf", runtimeIdentity: "fixture-runtime", eventCursor: 0, consoleSession: sessionPresent ? { id: "fixture-session" } : undefined as unknown as ConsoleSession,

    configuration: configuration === null ? null
      : { explorationEvery: 5, routerBuddyIds: routers, routerRetryIntervalSeconds: 600, defaultRoutingMode: "review", modelResponseWaitSeconds: 60, profileBuddyId: null, profileUnavailableReason: { code: "profile-not-configured", params: {} }, ...configuration },
    buddies: buddies(),
    ...modelFacts(buddies()), preferences: [],
 decisions: [],
    tasks: { pendingCount: 0 },
    capabilities: { selection: true },
    routingHealth,
    harnesses,
    ...extra,
  };
}

type Reply = (params: Record<string, any>) => unknown;

/** The board behind the page: it grants a write, takes a publication into its state and refuses every other command. */
export function fixture(state: Snapshot = snapshot(), replies: Record<string, Reply> = {}) {
  const published: Record<string, any>[] = [];
  const operations: string[] = [];

  const command = vi.fn(async (operation: string, params: Record<string, any>) => {
    operations.push(operation);
    if (replies[operation]) return replies[operation](params);

    if (operation === "user_policy_publish") {
      published.push(params);
      state = { ...state,
        configuration: state.configuration && { ...state.configuration, ...(params.configuration ?? {}) } };
      return { published: true,};
    }
    throw new Error(`Unexpected command: ${operation}`);
  });
  const api = {
    snapshot: vi.fn(async () => structuredClone(state)), command, task: vi.fn(),
    tasks: vi.fn(async () => ({ runs: [], total: 0, nextCursor: null })),
    macroTasks: vi.fn(async () => ({ groups: [], totals: { all: 0, active: 0, host: 0, review: 0 }, defaults: { firstLimit: 5, groupLimit: 20 }, cursor: 0, changed: false })),
  } as unknown as ConsoleApi;
  return { api, command, published, operations };
}

/** Opens the page at an address and waits until the roles section is drawn. */
export async function openRoles(f: ReturnType<typeof fixture>, hash = "#buddies/router/routing") {
  window.location.hash = hash;
  render(createElement(App, { suppliedApi: f.api }));
  await screen.findByRole("region", { name: "Router" });
}

export const rolesRegion = () => screen.getByRole("region", { name: "Router" });
export const section = (name: string) => within(rolesRegion()).getByRole("group", { name: name === "列表" ? "Router 列表" : name });
export const routerList = () => within(rolesRegion()).getByRole("table", { name: "Router 列表" });
export const queryRouterList = () => within(rolesRegion()).queryByRole("table", { name: "Router 列表" });
/** The complete names of the list's buddies, in the order of the list. */
export const listed = () => (queryRouterList() ? within(routerList()).getAllByRole("row").filter(row => row.hasAttribute("aria-label")) : []).map(item => item.getAttribute("aria-label"));
export const line = (quad: string) => within(rolesRegion()).getByRole("row", { name: quad });
export const moveUp = (quad: string) => within(rolesRegion()).getByRole("button", { name: `上移 ${quad}` });
export const moveDown = (quad: string) => within(rolesRegion()).getByRole("button", { name: `下移 ${quad}` });
export const remove = (quad: string) => within(rolesRegion()).getByRole("button", { name: `移除 ${quad}` });
export const addButton = () => within(rolesRegion()).getByRole("button", { name: "添加" });
export const addDialog = () => screen.getByRole("dialog", { name: "添加 Router" });
export const queryAddDialog = () => screen.queryByRole("dialog", { name: "添加 Router" });
/** The dialog's rows: the complete name of each buddy, with the reason where it cannot be added. */
export const choices = () => within(addDialog()).getAllByRole("button").filter(button => button.textContent !== "取消");
export const choice = (quad: string) => within(addDialog()).getByRole("button", { name: new RegExp(`^${quad.replace(/[.*+?^${}()|[\]\\/]/g, "\\$&")}`) });
export const modeOption = (name: string) => within(section("默认模式")).getByRole("radio", { name });
export const responseWaitInput = () => within(section("开始作答时限")).getByRole("spinbutton", { name: "开始作答时限" });
export const intervalInput = () => within(section("重试间隔")).getByRole("spinbutton", { name: "重试间隔秒数" });
export const saveButton = () => within(screen.getByRole("region", { name: "未保存的修改" })).getByRole("button", { name: /^(保存|重试同一保存)$/ });
export const queryDraftBar = () => screen.queryByRole("region", { name: "未保存的修改" });
/** The marks of a change that is not saved, in a section. */
export const unsavedIn = (name: string) => within(section(name)).queryAllByRole("img", { name: "未保存" });

/** Adds a buddy through the dialog. */
export async function addRouter(user: User, quad: string) {
  await user.click(addButton());
  await user.click(choice(quad));
  await waitFor(() => expect(queryAddDialog()).toBeNull());
}
