import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { type ConsoleApi } from "../api";
import { TooltipProvider } from "../components/ui/tooltip";
import { localNode, quotaGroup, remoteNode } from "../node-fixtures";
import { QuotaGroupsView } from "./QuotaGroupsView";
import { snapshot } from "./roles.testing";

const codexModel = { harness: "codex", provider: "openai", model: "gpt-5-codex" };
const miniModel = { harness: "codex", provider: "openai", model: "gpt-5-mini" };
const remoteCodex = { ...codexModel, nodeId: remoteNode.nodeId };
const shared = quotaGroup("shared", {
  name: "Shared", active: 2, members: [
    { ...codexModel, nodeId: localNode.nodeId, nodeAlias: localNode.alias, enabledEffortCount: 2 },
    { ...remoteCodex, nodeAlias: remoteNode.alias, enabledEffortCount: 1 },
  ],
});
const other = quotaGroup("other", {
  name: "Independent", members: [
    { ...miniModel, nodeId: localNode.nodeId, nodeAlias: localNode.alias, enabledEffortCount: 1 },
  ],
});

function open(
  command = vi.fn(async (..._args: unknown[]): Promise<unknown> => ({})),
  quotaGroups = [shared, other],
  target?: string,
) {
  const state = snapshot({ extra: { quotaGroups, executionNodes: [localNode, remoteNode] } });
  const refresh = vi.fn(async () => state);
  render(<TooltipProvider><QuotaGroupsView snapshot={state} api={{ command } as unknown as ConsoleApi}
    refresh={refresh} active canWrite location={{ view: "quota", ...(target ? { target } : {}) }} onNavigate={vi.fn()} /></TooltipProvider>);
  return { command, refresh };
}

const dataTransfer = () => ({ setData: vi.fn(), effectAllowed: "", dropEffect: "" });

afterEach(cleanup);

it("archives same-model services across nodes by default and merges split instances in one click", async () => {
  const localOnly = quotaGroup("g-local", {
    name: "codex / openai / gpt-5-codex",
    members: [{ ...codexModel, nodeId: localNode.nodeId, nodeAlias: localNode.alias, enabledEffortCount: 2 }],
  });
  const remoteOnly = quotaGroup("g-remote", {
    name: "gpt-5-codex · Windows lab",
    members: [{ ...remoteCodex, nodeAlias: remoteNode.alias, enabledEffortCount: 1 }],
  });
  const { command, refresh } = open(undefined, [localOnly, remoteOnly]);
  const user = userEvent.setup();

  const detail = screen.getByRole("region", { name: "gpt-5-codex" });
  expect(within(detail).getByText("当前分属 2 个额度组")).toBeTruthy();
  await user.click(within(detail).getByRole("button", { name: "合并到同一额度组" }));
  expect(command).toHaveBeenCalledExactlyOnceWith("quota_group_assign", {
    requestId: expect.any(String), groupId: "g-local", members: [remoteCodex],
  }, "csrf");
  await waitFor(() => expect(refresh).toHaveBeenCalledOnce());
});

it("drags a member onto a sidebar group row, moves via keyboard, and adds cross-model members", async () => {
  const { command, refresh } = open(undefined, [shared, other], "shared");
  const user = userEvent.setup();
  const transfer = dataTransfer();

  const detail = screen.getByRole("region", { name: "Shared" });
  const remoteRow = within(detail).getAllByRole("listitem")[1];
  const sidebarTarget = screen.getByRole("button", { name: /Independent/ });

  fireEvent.dragStart(remoteRow, { dataTransfer: transfer });
  fireEvent.dragOver(sidebarTarget, { dataTransfer: transfer });
  expect(sidebarTarget.getAttribute("data-drop-active")).toBe("true");
  fireEvent.drop(sidebarTarget, { dataTransfer: transfer });
  expect(command).toHaveBeenCalledExactlyOnceWith("quota_group_assign", {
    requestId: expect.any(String), groupId: "other", members: [remoteCodex],
  }, "csrf");
  await waitFor(() => expect(refresh).toHaveBeenCalledOnce());
  expect(sidebarTarget.hasAttribute("data-drop-active")).toBe(false);

  // Keyboard move offers only other groups and focuses the first target.
  const moveButton = within(remoteRow).getByRole("button", { name: "移动" });
  await waitFor(() => expect(moveButton.hasAttribute("disabled")).toBe(false));
  moveButton.focus();
  await user.keyboard("{Enter}");
  const moveDialog = screen.getByRole("dialog", { name: "移动模型服务" });
  expect(within(moveDialog).queryByRole("button", { name: /Shared/ })).toBeNull();
  expect(within(moveDialog).getByRole("button", { name: "新建额度组…" })).toBeTruthy();
  await waitFor(() => expect(document.activeElement).toBe(within(moveDialog).getByRole("button", { name: /Independent/ })));
  await user.keyboard("{Enter}");
  expect(command).toHaveBeenLastCalledWith("quota_group_assign", {
    requestId: expect.any(String), groupId: "other", members: [remoteCodex],
  }, "csrf");
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());

  // Cross-model batch add dialog assigns selected services from other groups into this group.
  await user.click(within(detail).getByRole("button", { name: "添加成员" }));
  const addDialog = screen.getByRole("dialog", { name: "向“Shared”添加模型服务" });
  await user.click(within(addDialog).getByRole("checkbox", { name: /gpt-5-mini/ }));
  await user.click(within(addDialog).getByRole("button", { name: "移入此组 (1)" }));
  expect(command).toHaveBeenLastCalledWith("quota_group_assign", {
    requestId: expect.any(String), groupId: "shared",
    members: [{ ...miniModel, nodeId: localNode.nodeId }],
  }, "csrf");
});

it("retries a split assignment against its already created group and request ID", async () => {
  const command = vi.fn(async (..._args: unknown[]): Promise<unknown> => ({}))
    .mockResolvedValueOnce({ groupId: "new-quota" })
    .mockRejectedValueOnce(new Error("Temporary failure"));
  const { refresh } = open(command, [shared, other], "shared");
  const transfer = dataTransfer();
  const detail = screen.getByRole("region", { name: "Shared" });
  const remoteRow = within(detail).getAllByRole("listitem")[1];

  fireEvent.dragStart(remoteRow, { dataTransfer: transfer });
  const split = screen.getByText("拖到此处拆分为新额度组");
  fireEvent.dragOver(split, { dataTransfer: transfer });
  fireEvent.drop(split, { dataTransfer: transfer });
  const error = await screen.findByRole("alert");
  expect(error.textContent).toContain("Temporary failure");
  expect(command).toHaveBeenNthCalledWith(1, "quota_group_create", {
    requestId: expect.any(String), name: "gpt-5-codex · Windows lab", concurrencyLimit: 2,
  }, "csrf");
  expect(command).toHaveBeenNthCalledWith(2, "quota_group_assign", {
    requestId: expect.any(String), groupId: "new-quota", members: [remoteCodex],
  }, "csrf");
  await userEvent.click(within(error).getByRole("button", { name: "重试" }));
  expect(command.mock.calls[2]).toEqual(command.mock.calls[1]);
  await waitFor(() => expect(refresh).toHaveBeenCalledTimes(2));
});

it("hides unenabled single-service defaults until Show all or search is used", async () => {
  const noise = quotaGroup("noise", {
    name: "codex / openai / unused-model",
    members: [{ harness: "codex", provider: "openai", model: "unused-model", nodeId: localNode.nodeId, nodeAlias: localNode.alias, enabledEffortCount: 0 }],
  });
  open(undefined, [shared, noise]);
  const user = userEvent.setup();

  const nav = () => screen.getByRole("navigation", { name: "同型模型归档列表" });
  expect(within(nav()).queryByRole("button", { name: /unused-model/ })).toBeNull();
  await user.type(screen.getByRole("searchbox", { name: "搜索模型、节点或额度组" }), "unused");
  expect(within(nav()).getByRole("button", { name: /unused-model/ })).toBeTruthy();
  await user.clear(screen.getByRole("searchbox", { name: "搜索模型、节点或额度组" }));
  expect(within(nav()).queryByRole("button", { name: /unused-model/ })).toBeNull();
  await user.click(screen.getByRole("checkbox", { name: /显示全部/ }));
  expect(within(nav()).getByRole("button", { name: /unused-model/ })).toBeTruthy();
});

it("keeps search usable for a deleted deep-link target and respects UTF-8 byte bounds on split names", async () => {
  const longAlias = "开发机".repeat(20);
  const longModel = "m".repeat(120);
  const longGroup = quotaGroup("long-g", {
    name: "Long shared",
    members: [
      { harness: "codex", provider: "openai", model: longModel, nodeId: localNode.nodeId, nodeAlias: localNode.alias, enabledEffortCount: 1 },
      { harness: "codex", provider: "openai", model: longModel, nodeId: remoteNode.nodeId, nodeAlias: longAlias, enabledEffortCount: 1 },
    ],
  });
  const command = vi.fn(async (..._args: unknown[]): Promise<unknown> => ({ groupId: "split-id" }));
  open(command, [longGroup, other], "deleted-group-id");
  const user = userEvent.setup();

  const search = screen.getByRole<HTMLInputElement>("searchbox", { name: "搜索模型、节点或额度组" });
  await user.type(search, "Long");
  expect(search.value).toBe("Long");
  const detail = screen.getByRole("region", { name: "Long shared" });
  const splitButtons = within(detail).getAllByRole("button", { name: "拆出" });
  await user.click(splitButtons[1]);
  const createdName = (command.mock.calls[0][1] as { name: string }).name;
  expect(new TextEncoder().encode(createdName).length).toBeLessThanOrEqual(256);
});

it("submits edited form values on Enter after a failure instead of re-triggering Retry", async () => {
  const command = vi.fn(async (..._args: unknown[]): Promise<unknown> => ({ groupId: "new-id" }))
    .mockRejectedValueOnce(new Error("First failed"))
    .mockResolvedValueOnce({ groupId: "second-id" });
  open(command, [shared, other], "shared");
  const user = userEvent.setup();

  await user.click(screen.getByRole("button", { name: "新建额度组" }));
  const dialog = screen.getByRole("dialog", { name: "新建额度组" });
  const nameInput = within(dialog).getByLabelText("额度组名称");
  await user.type(nameInput, "First");
  await user.click(within(dialog).getByRole("button", { name: "创建额度组" }));
  await within(dialog).findByRole("alert");
  await user.clear(nameInput);
  await user.type(nameInput, "Second{Enter}");
  expect(command).toHaveBeenCalledTimes(2);
  expect((command.mock.calls[1][1] as { name: string }).name).toBe("Second");
});

