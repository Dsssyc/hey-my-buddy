import { autostartFromSource } from "./autostart-fixtures";
import { fixtureBridge, localNode, remoteNode, nodeSnapshotFields } from "./node-fixtures";
import { afterEach, describe, expect, it, vi } from "vitest";
import { cleanup, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { App } from "./App";
import type { ConsoleApi } from "./api";
import type { Snapshot } from "./types";
import { emptyLive, liveMesh } from "./nodes/nodes.fixtures";
import { modelFacts } from "./buddies/model-fixtures";
import { levelSwitch, listed, pane, selectModel } from "./buddies/page.testing";

const FLASH = "local / dsh / deepseek-official / deepseek-flash";

const initial = (): Snapshot => { const snapshot: Snapshot = ({
  ...nodeSnapshotFields, csrfToken: "fixture-csrf", runtimeIdentity: "fixture-runtime", eventCursor: 0,
  consoleSession: { id: "fixture-session" },

  configuration: { explorationEvery: 5, routerBuddyIds: ["flash-off"], routerRetryIntervalSeconds: 600, defaultRoutingMode: "review" as const, modelResponseWaitSeconds: 60, profileBuddyId: null,
  },
  buddies: [
    { nodeId: "node-local", nodeAlias: "local", isLocal: true, effortRank: null,
      buddyId: "flash-off",
      alias: null,
      harness: "dsh",
      provider: "deepseek-official",
      model: "deepseek-flash",
      effort: "off",
      available: true,
      enabled: true,
      capabilities: ["text"],
      contextWindow: 1000000,
      source: "fixture",
      description: "",
    },
  ],

  preferences: [],
      models: [], modelCorrespondences: [],

  decisions: [],
  tasks: { pendingCount: 0 },
  capabilities: { selection: false },
}); return { ...snapshot, ...modelFacts(snapshot.buddies) }; };

const emptyMacroTasks = () => ({ groups: [], totals: { all: 0, active: 0, host: 0, review: 0 }, defaults: { firstLimit: 5, groupLimit: 20 }, cursor: 0, changed: false });

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  window.localStorage.clear();
  window.location.hash = "";
  document.documentElement.dataset.theme = "";
});

describe("console interactions", () => {
  it("keeps a local Buddy setting across pages without sending a write", async () => {
    const state = initial();
    const api = {
      publishedVersion: vi.fn(async () => null), runtimeVersion: vi.fn(async () => ({ running: { mode: "source", softwareVersion: null, contractVersion: null, schemaVersion: null, sourceCommit: null, installedAt: null }, installed: null })),
      autostart: vi.fn(async () => autostartFromSource), snapshot: vi.fn(async () => structuredClone(state)),
      command: vi.fn(), task: vi.fn(), macroTasks: vi.fn(async () => emptyMacroTasks()),
    } as unknown as ConsoleApi;
    const user = userEvent.setup();
    render(<App suppliedApi={api} />);
    await screen.findByRole("heading", { name: "暂无宏任务" });
    await user.click(within(screen.getByRole("navigation", { name: "主要导航" })).getByRole("link", { name: /^Buddy/ }));
    await listed(1, 1);
    expect(screen.queryByRole("region", { name: "未保存的修改" })).toBeNull();
    await selectModel(user, FLASH, "DSH");
    await user.click(levelSwitch("off"));
    expect(screen.getByRole("region", { name: "未保存的修改" })).toBeTruthy();
    await user.click(screen.getByRole("link", { name: "设置" }));
    expect(screen.queryByRole("region", { name: "未保存的修改" })).toBeNull();
    await user.click(within(screen.getByRole("navigation", { name: "主要导航" })).getByRole("link", { name: /Buddy/ }));
    expect(levelSwitch("off").getAttribute("aria-checked")).toBe("false");
    expect(api.command).not.toHaveBeenCalled();
  });

  it("addresses each page by its own name and opens the tasks for any other hash", async () => {
    const state = initial();
    const api = {
      publishedVersion: vi.fn(async () => null), runtimeVersion: vi.fn(async () => ({ running: { mode: "source", softwareVersion: null, contractVersion: null, schemaVersion: null, sourceCommit: null, installedAt: null }, installed: null })),
      autostart: vi.fn(async () => autostartFromSource), snapshot: vi.fn(async () => structuredClone(state)),
      command: vi.fn(),
      task: vi.fn(),
      macroTasks: vi.fn(async () => emptyMacroTasks()),
    } as unknown as ConsoleApi;
    const user = userEvent.setup();
    window.location.hash = "#buddies";
    const first = render(<App suppliedApi={api} />);
    await listed(1, 1);
    expect(screen.getByRole("heading", { name: "Buddy" })).toBeTruthy();
    first.unmount();
    // Retired bookmarks are hashes like any other the console does not know.
    for (const retired of ["#models", "#nodes"]) {
      window.location.hash = retired;
      const fallback = render(<App suppliedApi={api} />);
      expect((await screen.findByRole("link", { name: "任务" })).getAttribute("aria-current")).toBe("page");
      fallback.unmount();
    }
    window.location.hash = "#settings";
    render(<App suppliedApi={api} />);
    await screen.findByRole("heading", { name: "主题" });
    await user.click(within(screen.getByRole("navigation", { name: "主要导航" })).getByRole("link", { name: /^Buddy/ }));
    await listed(1, 1);
    await user.click(screen.getByRole("link", { name: "设置" }));
    await screen.findByRole("heading", { name: "主题" });
    expect(window.location.hash).toBe("#settings");
    expect(api.command).not.toHaveBeenCalled();
  });

  it("hides Mesh on a fresh single-node board until enabled, without polling live topology while off", async () => {
    const state = initial();
    state.executionNodes = [localNode];
    const nodesLive = vi.fn(async () => emptyLive);
    const api = {
      autostart: vi.fn(async () => autostartFromSource), snapshot: vi.fn(async () => state), nodesLive,
      command: vi.fn(), macroTasks: vi.fn(async () => emptyMacroTasks()),
    } as unknown as ConsoleApi;
    window.location.hash = "#mesh";
    const user = userEvent.setup();
    render(<App suppliedApi={api} />);
    const nav = await screen.findByRole("navigation", { name: "主要导航" });
    expect(within(nav).getAllByRole("link").map(link => link.getAttribute("href"))).toEqual(["#tasks", "#buddies", "#settings"]);
    expect(screen.getByRole("heading", { name: "Mesh 未启用" })).toBeTruthy();
    expect(nodesLive).not.toHaveBeenCalled();

    await user.click(screen.getByRole("button", { name: "启用 Mesh" }));
    expect(within(nav).getAllByRole("link").map(link => link.getAttribute("href"))).toEqual(["#tasks", "#mesh", "#buddies", "#settings"]);
    expect(await screen.findByRole("complementary", { name: "节点检查器" })).toBeTruthy();
    expect(nodesLive).toHaveBeenCalledTimes(1);
    expect(api.command).not.toHaveBeenCalled();
  });

  it("opens the Mesh tab when Bridges exist and navigates to Models scoped to the selected node", async () => {
    const state = initial();
    state.executionNodes = [localNode, remoteNode];
    state.bridges = [fixtureBridge];
    const api = {
      autostart: vi.fn(async () => autostartFromSource), snapshot: vi.fn(async () => state), nodesLive: vi.fn(async () => liveMesh),
      command: vi.fn(), macroTasks: vi.fn(async () => emptyMacroTasks()),
    } as unknown as ConsoleApi;
    window.location.hash = "#tasks";
    const user = userEvent.setup();
    render(<App suppliedApi={api} />);
    const nav = await screen.findByRole("navigation", { name: "主要导航" });
    expect(within(nav).getAllByRole("link").map(link => link.getAttribute("href"))).toEqual(["#tasks", "#mesh", "#buddies", "#settings"]);
    const mesh = within(nav).getByRole("link", { name: "Mesh" });
    await user.click(mesh);
    expect(mesh.getAttribute("aria-current")).toBe("page");
    await user.click(await screen.findByRole("button", { name: /Windows lab/ }));
    await user.click(screen.getByRole("link", { name: /管理此节点的 Buddy/ }));
    await screen.findByRole("button", { name: /节点范围.*Windows lab/ });
    expect(window.location.hash).toBe("#buddies/models/node/node-remote");
    expect(api.command).not.toHaveBeenCalled();
  });

  it("opens evaluation from the buddy's sample count without a write", async () => {
    const state = initial();
    const command = vi.fn(async (operation: string) => {
      throw new Error(`Unexpected command: ${operation}`);
    });
    const api = {
      publishedVersion: vi.fn(async () => null), runtimeVersion: vi.fn(async () => ({ running: { mode: "source", softwareVersion: null, contractVersion: null, schemaVersion: null, sourceCommit: null, installedAt: null }, installed: null })),
      autostart: vi.fn(async () => autostartFromSource), snapshot: vi.fn(async () => structuredClone(state)),
      command,
      task: vi.fn(),
      macroTasks: vi.fn(async () => emptyMacroTasks()),
    } as unknown as ConsoleApi;
    const user = userEvent.setup();
    window.location.hash = "#buddies";
    render(<App suppliedApi={api} />);
    await listed(1, 1);
    await selectModel(user, FLASH, "DSH");
    expect(screen.queryByRole("button", { name: "记录待整理观察" })).toBeNull();
    expect(screen.queryByRole("button", { name: "评价维护" })).toBeNull();
    // The effort selector stays local; the sample count carries a stable evaluation address.
    expect(within(pane()).getAllByRole("button").filter(button => button.getAttribute("aria-label") !== null).map(button => button.getAttribute("aria-label"))).toEqual(["off"]);
    expect(within(pane()).queryByRole("button", { name: /评价与领域经验/ })).toBeNull();
    const samples = within(pane()).getByRole("link", { name: "0 次" });
    expect(samples.getAttribute("href")).toBe("#buddies/evaluation/dsh/deepseek-flash/off");
    await user.click(samples);
    expect(window.location.hash).toBe(samples.getAttribute("href"));
    expect(screen.getByRole("region", { name: "评价" })).toBeTruthy();
    expect(command).not.toHaveBeenCalled();
  });

  // D2-A1/A2: a hidden bootstrap leaves startup or shows the existing error UI.
  it.each([false, true])("finishes the hidden bootstrap through the existing App presentation (failure=%s)", async failure => {
    vi.spyOn(document, "visibilityState", "get").mockReturnValue("hidden");
    const api = {
      autostart: vi.fn(async () => autostartFromSource),
      snapshot: failure ? vi.fn(async () => { throw new Error("fixture offline"); }) : vi.fn(async () => initial()),
      command: vi.fn(),
      macroTasks: vi.fn(async () => emptyMacroTasks()),
    } as unknown as ConsoleApi;
    render(<App suppliedApi={api} />);
    if (failure) {
      expect(await screen.findByRole("heading", { name: "暂时无法连接黑板" })).toBeTruthy();
      expect(screen.getByRole("alert").textContent).toBe("fixture offline");
      expect(screen.getByRole("button", { name: "重新连接" })).toBeTruthy();
      expect(screen.queryByRole("navigation", { name: "主要导航" })).toBeNull();
    } else {
      expect(await screen.findByRole("navigation", { name: "主要导航" })).toBeTruthy();
      expect(screen.queryByRole("alert")).toBeNull();
    }
    expect(screen.queryByRole("heading", { name: "正在连接本地黑板" })).toBeNull();
    expect(screen.queryByText("正在连接…")).toBeNull();
    expect(api.snapshot).toHaveBeenCalledTimes(1);
    expect(api.command).not.toHaveBeenCalled();
  });
});
