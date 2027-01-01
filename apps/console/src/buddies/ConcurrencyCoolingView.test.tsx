import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { type ConsoleApi } from "../api";
import { TooltipProvider } from "../components/ui/tooltip";
import { concurrencyGroup, coolingGroup, localNode, remoteNode, standaloneCooling } from "../node-fixtures";
import type { ConcurrencyGroup, CoolingGroup, StandaloneCooling } from "../types";
import { ConcurrencyCoolingView } from "./ConcurrencyCoolingView";
import type { LimitSection } from "./navigation";
import { snapshot } from "./roles.testing";

const codexModel = { harness: "codex", provider: "openai", model: "gpt-5-codex" };
const miniModel = { harness: "codex", provider: "openai", model: "gpt-5-mini" };
const dshModel = { harness: "dsh", provider: "deepseek-official", model: "deepseek-v4-flash" };
const agyClaude = { harness: "antigravity", provider: "antigravity", model: "claude-opus-5-5" };
const agyGemini = { harness: "antigravity", provider: "antigravity", model: "gemini-4-neon" };
const remoteCodex = { ...codexModel, nodeId: remoteNode.nodeId };

const shared = concurrencyGroup("shared", {
  name: "Shared", active: 2, members: [
    { ...codexModel, nodeId: localNode.nodeId, nodeAlias: localNode.alias, enabledEffortCount: 2 },
    { ...remoteCodex, nodeAlias: remoteNode.alias, enabledEffortCount: 1 },
  ],
});
const other = concurrencyGroup("other", {
  name: "Independent", limit: 2, members: [
    { ...miniModel, nodeId: localNode.nodeId, nodeAlias: localNode.alias, enabledEffortCount: 1 },
  ],
});

function open({
  command = vi.fn(async (..._args: unknown[]): Promise<unknown> => ({ groupId: "created-id" })),
  concurrencyGroups = [shared, other],
  coolingGroups = [],
  standalone = [],
  limitSection,
  target,
}: {
  command?: ReturnType<typeof vi.fn>;
  concurrencyGroups?: ConcurrencyGroup[];
  coolingGroups?: CoolingGroup[];
  standalone?: StandaloneCooling[];
  limitSection?: LimitSection;
  target?: string;
} = {}) {
  localStorage.clear();
  const state = snapshot({
    extra: {
      concurrencyGroups,
      coolingGroups,
      standaloneCooling: standalone,
      executionNodes: [localNode, remoteNode],
    },
  });
  const refresh = vi.fn(async () => state);
  render(<TooltipProvider>
    <ConcurrencyCoolingView
      snapshot={state}
      api={{ command } as unknown as ConsoleApi}
      refresh={refresh}
      active
      canWrite
      location={{ view: "limits", ...(limitSection ? { limitSection } : {}), ...(target ? { target } : {}) }}
      onNavigate={vi.fn()} />
  </TooltipProvider>);
  return { command, refresh };
}

const dataTransfer = () => ({ setData: vi.fn(), effectAllowed: "", dropEffect: "" });

afterEach(() => {
  cleanup();
  localStorage.clear();
});

it("strips default prefixes, shows harnesses alongside service scope, and collapses disabled members", async () => {
  const defaultEnabled = concurrencyGroup("g-default", {
    name: "codex / openai / gpt-5-codex",
    members: [
      { ...codexModel, nodeId: localNode.nodeId, nodeAlias: localNode.alias, enabledEffortCount: 2 },
      { ...remoteCodex, nodeAlias: remoteNode.alias, enabledEffortCount: 0 },
    ],
  });
  const byokPool = concurrencyGroup("g-byok", {
    name: "BYOK Shared Pool",
    members: [
      { ...miniModel, nodeId: localNode.nodeId, nodeAlias: localNode.alias, enabledEffortCount: 1 },
      { ...dshModel, nodeId: localNode.nodeId, nodeAlias: localNode.alias, enabledEffortCount: 1 },
    ],
  });
  const disabledMulti = concurrencyGroup("g-disabled", {
    name: "codex / openai / unused-model",
    members: [
      { harness: "codex", provider: "openai", model: "unused-model", nodeId: localNode.nodeId, nodeAlias: localNode.alias, enabledEffortCount: 0 },
      { harness: "codex", provider: "openai", model: "unused-model", nodeId: remoteNode.nodeId, nodeAlias: remoteNode.alias, enabledEffortCount: 0 },
    ],
  });
  open({ concurrencyGroups: [defaultEnabled, byokPool, disabledMulti] });
  const user = userEvent.setup();

  const nav = screen.getByRole("navigation", { name: "并发组列表" });
  const byok = within(nav).getByRole("button", { name: /BYOK Shared Pool.*2 项/ });
  expect(byok.querySelector("[data-slot=harness-slot]")?.getAttribute("aria-description")).toBe("2 个 Harness：DSH · Codex");
  const defaultBtn = within(nav).getByRole("button", { name: /gpt-5-codex.*2 节点/ });
  expect(defaultBtn.textContent).not.toContain("codex / openai /");
  expect(within(nav).queryByRole("button", { name: /unused-model/ })).toBeNull();

  await user.click(defaultBtn);
  const detail = screen.getByRole("region", { name: "gpt-5-codex" });
  expect(within(detail).getAllByRole("listitem")).toHaveLength(1);
  expect(detail.querySelector('[data-slot="concurrency-hidden-members"]')?.textContent).toContain("Windows lab");

  const search = screen.getByRole("searchbox", { name: "搜索模型、节点或并发组" });
  await user.type(search, "unused");
  expect(within(nav).getByRole("button", { name: /unused-model/ })).toBeTruthy();
  await user.clear(search);
  expect(within(nav).queryByRole("button", { name: /unused-model/ })).toBeNull();

  await user.click(within(nav).getByRole("button", { name: /gpt-5-codex/ }));
  await user.click(screen.getByRole("checkbox", { name: "显示未启用" }));
  expect(within(nav).getByRole("button", { name: /unused-model/ })).toBeTruthy();
  expect(within(screen.getByRole("region", { name: "gpt-5-codex" })).getAllByRole("listitem")).toHaveLength(2);
});

it("drags, moves via keyboard, atomically splits, and filters multi-dimensionally in concurrency groups", async () => {
  const agyGroup = concurrencyGroup("agy-g", {
    name: "antigravity / antigravity / gemini-4-neon",
    members: [
      { ...agyGemini, nodeId: localNode.nodeId, nodeAlias: localNode.alias, enabledEffortCount: 1 },
      { ...agyClaude, nodeId: localNode.nodeId, nodeAlias: localNode.alias, enabledEffortCount: 1 },
    ],
  });
  const { command, refresh } = open({ concurrencyGroups: [shared, other, agyGroup], limitSection: "concurrency", target: "shared" });
  const user = userEvent.setup();
  const transfer = dataTransfer();

  const detail = screen.getByRole("region", { name: "Shared" });
  const remoteRow = within(detail).getAllByRole("listitem")[1];
  const sidebarTarget = screen.getByRole("button", { name: /Independent/ });

  fireEvent.dragStart(remoteRow, { dataTransfer: transfer });
  fireEvent.dragOver(sidebarTarget, { dataTransfer: transfer });
  expect(sidebarTarget.getAttribute("data-drop-active")).toBe("true");
  fireEvent.drop(sidebarTarget, { dataTransfer: transfer });
  expect(command).toHaveBeenCalledExactlyOnceWith("concurrency_group_assign", {
    requestId: expect.any(String), groupId: "other", members: [remoteCodex],
  }, "csrf");
  await waitFor(() => expect(refresh).toHaveBeenCalledOnce());

  // Atomic split via drag to split target creates and assigns in one RPC call.
  fireEvent.dragStart(remoteRow, { dataTransfer: transfer });
  const splitZone = screen.getByText("拖到此处拆分为新并发组");
  fireEvent.dragOver(splitZone, { dataTransfer: transfer });
  fireEvent.drop(splitZone, { dataTransfer: transfer });
  expect(command).toHaveBeenLastCalledWith("concurrency_group_create", {
    requestId: expect.any(String),
    name: "gpt-5-codex · Windows lab",
    concurrencyLimit: 2,
    members: [remoteCodex],
  }, "csrf");

  // Multi-dimensional picker filters by harness and selects all filtered in one click.
  await user.click(within(detail).getByRole("button", { name: "添加成员" }));
  const addDialog = screen.getByRole("dialog", { name: "向“Shared”添加模型服务" });
  await user.click(within(addDialog).getByRole("button", { name: "Antigravity" }));
  await user.click(within(addDialog).getByRole("button", { name: "全选筛选 (2)" }));
  await user.click(within(addDialog).getByRole("button", { name: "移入并发组 (2)" }));
  expect(command).toHaveBeenLastCalledWith("concurrency_group_assign", {
    requestId: expect.any(String),
    groupId: "shared",
    members: expect.arrayContaining([
      { ...agyClaude, nodeId: localNode.nodeId },
      { ...agyGemini, nodeId: localNode.nodeId },
    ]),
  }, "csrf");
});

it("manages sparse cooling groups: empty state, standalone active banner, creation with picker, clearing, removing, and dissolving", async () => {
  const future = new Date(Date.now() + 3600_000).toISOString();
  const agyGroup = concurrencyGroup("agy-g", {
    name: "Antigravity models",
    members: [
      { ...agyClaude, nodeId: localNode.nodeId, nodeAlias: localNode.alias, enabledEffortCount: 1 },
      { ...agyGemini, nodeId: localNode.nodeId, nodeAlias: localNode.alias, enabledEffortCount: 1 },
    ],
  });
  const solo = standaloneCooling({
    ...agyClaude,
    nodeId: localNode.nodeId,
    nodeAlias: localNode.alias,
    coolingUntil: future,
    consecutiveRejections: 2,
  });
  const { command } = open({
    concurrencyGroups: [shared, agyGroup],
    coolingGroups: [],
    standalone: [solo],
    limitSection: "cooling",
  });
  const user = userEvent.setup();

  // Calm empty state + active standalone cooling banner with clear & quick-create actions.
  expect(screen.getByText("尚未建立冷却组")).toBeTruthy();
  const strip = document.querySelector('[data-slot="active-cooling-strip"]') as HTMLElement;
  expect(strip).toBeTruthy();
  expect(within(strip).getByText("claude-opus-5-5")).toBeTruthy();

  // Clear standalone cooling sends cooling_clear with exact model service identity.
  await user.click(within(strip).getByRole("button", { name: "解除冷却" }));
  expect(command).toHaveBeenLastCalledWith("cooling_clear", {
    requestId: expect.any(String),
    nodeId: localNode.nodeId,
    harness: "antigravity",
    provider: "antigravity",
    model: "claude-opus-5-5",
  }, "csrf");

  // Quick-create cooling group from standalone item pre-selects it and allows adding sibling models atomically.
  await user.click(within(strip).getByRole("button", { name: "建冷却组" }));
  const createDialog = screen.getByRole("dialog", { name: "新建冷却组" });
  const nameInput = within(createDialog).getByLabelText("冷却组名称") as HTMLInputElement;
  expect(nameInput.value).toContain("Antigravity");
  await user.click(within(createDialog).getByRole("button", { name: "创建冷却组 (1)" }));
  expect(command).toHaveBeenLastCalledWith("cooling_group_create", {
    requestId: expect.any(String),
    name: nameInput.value,
    members: [{ ...agyClaude, nodeId: localNode.nodeId }],
  }, "csrf");
});

it("supports clearing, removing members, and confirmed dissolution on existing cooling groups", async () => {
  const future = new Date(Date.now() + 3600_000).toISOString();
  const pool = coolingGroup("cool-gemini", {
    name: "Gemini Bucket",
    coolingUntil: future,
    consecutiveRejections: 2,
    members: [
      { ...agyGemini, nodeId: localNode.nodeId, nodeAlias: localNode.alias, enabledEffortCount: 1 },
      { ...dshModel, nodeId: localNode.nodeId, nodeAlias: localNode.alias, enabledEffortCount: 1 },
    ],
  });
  const { command } = open({
    concurrencyGroups: [shared, other],
    coolingGroups: [pool],
    limitSection: "cooling",
    target: "cool-gemini",
  });
  const user = userEvent.setup();

  const detail = screen.getByRole("region", { name: "Gemini Bucket" });
  await user.click(within(detail).getByRole("button", { name: "解除冷却" }));
  expect(command).toHaveBeenLastCalledWith("cooling_clear", {
    requestId: expect.any(String), groupId: "cool-gemini",
  }, "csrf");

  // Remove one member back to standalone cooling (groupId: null).
  await user.click(within(detail).getAllByRole("button", { name: "移出" })[0]);
  expect(command).toHaveBeenLastCalledWith("cooling_group_assign", {
    requestId: expect.any(String),
    groupId: null,
    members: [expect.objectContaining({ nodeId: localNode.nodeId })],
  }, "csrf");

  // Dissolving a non-empty cooling group opens a confirmation dialog, then calls cooling_group_delete.
  await user.click(within(detail).getByRole("button", { name: "解散冷却组" }));
  const confirm = screen.getByRole("dialog", { name: "解散冷却组“Gemini Bucket”？" });
  await user.click(within(confirm).getByRole("button", { name: "确认解散" }));
  expect(command).toHaveBeenLastCalledWith("cooling_group_delete", {
    requestId: expect.any(String), groupId: "cool-gemini",
  }, "csrf");
});

it("shows a provider subtitle in concurrency sidebar only when two visible default groups share the same harness and model", async () => {
  const glmActive = concurrencyGroup("glm-active", {
    name: "zcode / bigmodel-api-2 / GLM-5.4", active: 1,
    members: [{ harness: "zcode", provider: "bigmodel-api-2", model: "GLM-5.4", nodeId: localNode.nodeId, nodeAlias: localNode.alias, enabledEffortCount: 1 }],
  });
  const glmDisabled = concurrencyGroup("glm-disabled", {
    name: "zcode / bigmodel-standard-api / GLM-5.4",
    members: [{ harness: "zcode", provider: "bigmodel-standard-api", model: "GLM-5.4", nodeId: localNode.nodeId, nodeAlias: localNode.alias, enabledEffortCount: 0 }],
  });
  open({ concurrencyGroups: [glmActive, glmDisabled] });
  const user = userEvent.setup();

  const nav = screen.getByRole("navigation", { name: "并发组列表" });
  const activeBtn = within(nav).getByRole("button", { name: /GLM-5\.4/ });
  expect(activeBtn.textContent).not.toContain("bigmodel-api-2");
  expect(screen.queryByRole("checkbox", { name: /显示单模型默认组/ })).toBeNull();

  await user.click(screen.getByRole("checkbox", { name: "显示未启用" }));
  await user.click(screen.getByRole("checkbox", { name: "显示单模型默认组（1）" }));
  const both = within(nav).getAllByRole("button", { name: /GLM-5\.4/ });
  expect(both).toHaveLength(2);
  expect(both.map(button => button.textContent).join(" ")).toContain("bigmodel-api-2");
  expect(both.map(button => button.textContent).join(" ")).toContain("bigmodel-standard-api");
});

it("collapses untouched single defaults and surfaces matching services through search, the toggle and deep links", async () => {
  const idle = concurrencyGroup("idle", { name: "Untouched default", members: other.members });
  const occupied = concurrencyGroup("busy", { name: "Occupied default", active: 1, members: other.members });
  open({ concurrencyGroups: [idle, shared, other, occupied] });
  const nav = within(screen.getByRole("navigation", { name: "并发组列表" }));
  expect(nav.getAllByRole("button")).toHaveLength(3);
  expect(nav.queryByRole("button", { name: /Untouched default/ })).toBeNull();
  const user = userEvent.setup();
  const search = screen.getByRole("searchbox", { name: "搜索模型、节点或并发组" });
  await user.type(search, "Untouched");
  expect(nav.getAllByRole("button")).toHaveLength(1);
  expect(nav.getByRole("button", { name: /Untouched default/ })).toBeTruthy();
  await user.clear(search);
  const toggle = screen.getByRole("checkbox", { name: "显示单模型默认组（1）" });
  await user.click(toggle);
  expect(nav.getByRole("button", { name: /Untouched default/ })).toBeTruthy();
  await user.click(toggle);
  expect(nav.queryByRole("button", { name: /Untouched default/ })).toBeNull();
  cleanup();

  open({ concurrencyGroups: [shared, idle], limitSection: "concurrency", target: "idle" });
  expect(screen.getByRole("button", { name: /Untouched default/ }).getAttribute("aria-current")).toBe("true");
  expect(screen.getByRole("region", { name: "Untouched default" })).toBe(document.activeElement);
  expect(screen.getByRole("checkbox", { name: "显示单模型默认组（1）" }).getAttribute("aria-checked")).toBe("false");
});

it("explains concurrency groups and cooling groups via the toolbar help popover", async () => {
  open();
  const user = userEvent.setup();

  await user.click(screen.getByRole("button", { name: "并发组与冷却组说明" }));
  const help = screen.getByRole("dialog", { name: "并发组与冷却组说明" });
  expect(help.textContent).toContain("同时运行的任务总数");
  expect(help.textContent).toContain("只冷却自身");
  expect(help.textContent).toContain("互不绑定");
});

it("edits the short default name in place and sends the name and limit as separate updates", async () => {
  const group = { ...shared, name: "codex / openai / gpt-5-codex" };
  const { command, refresh } = open({ concurrencyGroups: [group], target: group.groupId });
  const user = userEvent.setup();
  const detail = screen.getByRole("region", { name: "gpt-5-codex" });
  const name = within(detail).getByRole<HTMLInputElement>("textbox", { name: "并发组名称" });
  const limit = within(detail).getByRole<HTMLInputElement>("spinbutton", { name: "并发上限" });
  expect(name.value).toBe("gpt-5-codex");

  await user.type(name, "{Enter}");
  await user.clear(name);
  expect(within(detail).getByRole("alert").textContent).toBe("请输入并发组名称。");
  await user.type(name, "{Escape}");
  expect(name.value).toBe("gpt-5-codex");
  await user.clear(limit);
  await user.type(limit, "1.5{Enter}");
  expect(within(detail).getByRole("alert").textContent).toBe("请输入正整数。");
  await user.type(limit, "{Escape}");
  await user.click(within(detail).getByRole("button", { name: "提高并发上限" }));
  expect(limit.value).toBe("3");
  expect(within(detail).getByText(/服务条款和速率限制/)).toBeTruthy();
  expect(command).not.toHaveBeenCalled();
  await user.type(limit, "{Enter}");
  expect(command).toHaveBeenCalledExactlyOnceWith("concurrency_group_update", {
    groupId: group.groupId, concurrencyLimit: 3, requestId: expect.any(String),
  }, "csrf");
  await waitFor(() => expect(refresh).toHaveBeenCalledOnce());

  await user.clear(name);
  await user.type(name, "  Research account  {Enter}");
  expect(command).toHaveBeenLastCalledWith("concurrency_group_update", {
    groupId: group.groupId, name: "Research account", requestId: expect.any(String),
  }, "csrf");
  expect(screen.queryByRole("dialog")).toBeNull();
});

it("renames a cooling group through its inline name field", async () => {
  const group = coolingGroup("pool", { name: "Shared quota" });
  const { command } = open({ coolingGroups: [group], limitSection: "cooling" });
  const user = userEvent.setup();
  const detail = within(screen.getByRole("region", { name: group.name }));
  const name = detail.getByRole<HTMLInputElement>("textbox", { name: "冷却组名称" });
  await user.clear(name);
  await user.type(name, "Cancelled name");
  await user.click(detail.getByRole("button", { name: "取消" }));
  expect(name.value).toBe(group.name);
  expect(command).not.toHaveBeenCalled();
  await user.clear(name);
  await user.type(name, "Team quota");
  await user.click(detail.getByRole("button", { name: "保存" }));
  expect(command).toHaveBeenCalledExactlyOnceWith("cooling_group_update", {
    groupId: group.groupId, name: "Team quota", requestId: expect.any(String),
  }, "csrf");
});
