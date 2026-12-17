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
const dshModel = { harness: "dsh", provider: "deepseek-official", model: "deepseek-v4-flash" };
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
  localStorage.clear();
  const state = snapshot({ extra: { quotaGroups, executionNodes: [localNode, remoteNode] } });
  const refresh = vi.fn(async () => state);
  render(<TooltipProvider><QuotaGroupsView snapshot={state} api={{ command } as unknown as ConsoleApi}
    refresh={refresh} active canWrite location={{ view: "quota", ...(target ? { target } : {}) }} onNavigate={vi.fn()} /></TooltipProvider>);
  return { command, refresh };
}

const dataTransfer = () => ({ setData: vi.fn(), effectAllowed: "", dropEffect: "" });

afterEach(() => {
  cleanup();
  localStorage.clear();
});

it("strips redundant default prefixes, highlights cross-harness pools, and hides disabled groups and members by default", async () => {
  const defaultEnabled = quotaGroup("g-default", {
    name: "codex / openai / gpt-5-codex",
    members: [
      { ...codexModel, nodeId: localNode.nodeId, nodeAlias: localNode.alias, enabledEffortCount: 2 },
      { ...remoteCodex, nodeAlias: remoteNode.alias, enabledEffortCount: 0 },
    ],
  });
  const byokPool = quotaGroup("g-byok", {
    name: "BYOK Shared Pool",
    members: [
      { ...miniModel, nodeId: localNode.nodeId, nodeAlias: localNode.alias, enabledEffortCount: 1 },
      { ...dshModel, nodeId: localNode.nodeId, nodeAlias: localNode.alias, enabledEffortCount: 1 },
    ],
  });
  const disabledMulti = quotaGroup("g-disabled", {
    name: "codex / openai / unused-model",
    members: [
      { harness: "codex", provider: "openai", model: "unused-model", nodeId: localNode.nodeId, nodeAlias: localNode.alias, enabledEffortCount: 0 },
      { harness: "codex", provider: "openai", model: "unused-model", nodeId: remoteNode.nodeId, nodeAlias: remoteNode.alias, enabledEffortCount: 0 },
    ],
  });
  open(undefined, [defaultEnabled, byokPool, disabledMulti]);
  const user = userEvent.setup();

  const nav = screen.getByRole("navigation", { name: "额度组列表" });
  // Cross-harness BYOK pool is emphasized and visible; default group strips "codex / openai / " prefix.
  expect(within(nav).getByRole("button", { name: /BYOK Shared Pool.*跨 Harness · 2/ })).toBeTruthy();
  const defaultBtn = within(nav).getByRole("button", { name: /gpt-5-codex.*2 节点/ });
  expect(defaultBtn.textContent).not.toContain("codex / openai /");
  // Zero-enabled multi-node group stays hidden until Show disabled is checked.
  expect(within(nav).queryByRole("button", { name: /unused-model/ })).toBeNull();

  // Clicking the default group hides its disabled Windows member behind an inline reveal footer.
  await user.click(defaultBtn);
  const detail = screen.getByRole("region", { name: "gpt-5-codex" });
  expect(within(detail).getAllByRole("listitem")).toHaveLength(1);
  expect(detail.querySelector('[data-slot="quota-hidden-members"]')?.textContent).toContain("Windows lab");

  // Searching for a disabled group offers one-click reveal of hidden matches.
  const search = screen.getByRole("searchbox", { name: "搜索模型、节点或额度组" });
  await user.type(search, "unused");
  await user.click(screen.getByRole("button", { name: "显示未启用（1 个匹配）" }));
  expect(within(nav).getByRole("button", { name: /unused-model/ })).toBeTruthy();
  await user.clear(search);

  // Now disabled members also appear in detail view.
  await user.click(within(nav).getByRole("button", { name: /gpt-5-codex/ }));
  expect(within(screen.getByRole("region", { name: "gpt-5-codex" })).getAllByRole("listitem")).toHaveLength(2);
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

it("shows a provider subtitle in the sidebar only when two visible default groups share the same harness and model", async () => {
  const glmActive = quotaGroup("glm-active", {
    name: "zcode / bigmodel-api-2 / GLM-5.4",
    members: [{ harness: "zcode", provider: "bigmodel-api-2", model: "GLM-5.4", nodeId: localNode.nodeId, nodeAlias: localNode.alias, enabledEffortCount: 1 }],
  });
  const glmDisabled = quotaGroup("glm-disabled", {
    name: "zcode / bigmodel-standard-api / GLM-5.4",
    members: [{ harness: "zcode", provider: "bigmodel-standard-api", model: "GLM-5.4", nodeId: localNode.nodeId, nodeAlias: localNode.alias, enabledEffortCount: 0 }],
  });
  open(undefined, [glmActive, glmDisabled]);
  const user = userEvent.setup();

  const nav = screen.getByRole("navigation", { name: "额度组列表" });
  const activeBtn = within(nav).getByRole("button", { name: /GLM-5\.4/ });
  expect(activeBtn.textContent).not.toContain("bigmodel-api-2");

  await user.click(screen.getByRole("checkbox", { name: "显示未启用" }));
  const both = within(nav).getAllByRole("button", { name: /GLM-5\.4/ });
  expect(both).toHaveLength(2);
  expect(both.map(button => button.textContent).join(" ")).toContain("bigmodel-api-2");
  expect(both.map(button => button.textContent).join(" ")).toContain("bigmodel-standard-api");
});
