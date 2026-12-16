import { cleanup, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { type ConsoleApi } from "../api";
import { TooltipProvider } from "../components/ui/tooltip";
import { localNode, quotaGroup, remoteNode } from "../node-fixtures";
import { QuotaGroupsView } from "./QuotaGroupsView";
import { snapshot } from "./roles.testing";

const model = { harness: "codex", provider: "openai", model: "gpt-5-codex" };
const member = { ...model, nodeId: remoteNode.nodeId };
const shared = quotaGroup("shared", { name: "Shared", active: 2, members: [
  { ...model, nodeId: localNode.nodeId, nodeAlias: localNode.alias, enabledEffortCount: 2 },
  { ...member, nodeAlias: remoteNode.alias, enabledEffortCount: 1 },
] });
const other = quotaGroup("other", { name: "Independent" });

function open(command = vi.fn(async (..._args: unknown[]): Promise<unknown> => ({}))) {
  const state = snapshot({ extra: { quotaGroups: [shared, other], executionNodes: [localNode, remoteNode] } });
  const refresh = vi.fn(async () => state);
  render(<TooltipProvider><QuotaGroupsView snapshot={state} api={{ command } as unknown as ConsoleApi}
    refresh={refresh} active canWrite location={{ view: "quota" }} onNavigate={vi.fn()} /></TooltipProvider>);
  return { command, refresh };
}

const remoteRow = () => within(screen.getByRole("region", { name: "Shared" })).getAllByRole("listitem")[1];
const dataTransfer = () => ({ setData: vi.fn(), effectAllowed: "", dropEffect: "" });

afterEach(cleanup);

it("highlights a destination and assigns the remote service by its complete identity", async () => {
  const { command, refresh } = open();
  const transfer = dataTransfer();
  const target = screen.getByRole("region", { name: "Independent" });
  fireEvent.dragStart(remoteRow(), { dataTransfer: transfer });
  fireEvent.dragOver(target, { dataTransfer: transfer });
  expect(target.getAttribute("data-drop-active")).toBe("true");
  fireEvent.drop(target, { dataTransfer: transfer });
  expect(command).toHaveBeenCalledExactlyOnceWith("quota_group_assign", {
    requestId: expect.any(String), groupId: "other", members: [member],
  }, "csrf");
  await waitFor(() => expect(refresh).toHaveBeenCalledOnce());
  expect(target.hasAttribute("data-drop-active")).toBe(false);
});

it("moves from the keyboard and only offers other groups", async () => {
  const { command } = open();
  const user = userEvent.setup();
  within(remoteRow()).getByRole("button", { name: "移动" }).focus();
  await user.keyboard("{Enter}");
  const dialog = screen.getByRole("dialog", { name: "移动模型服务" });
  expect(within(dialog).queryByRole("button", { name: "Shared" })).toBeNull();
  expect(within(dialog).getByRole("button", { name: "新建额度组…" })).toBeTruthy();
  await waitFor(() => expect(document.activeElement).toBe(within(dialog).getByRole("button", { name: "Independent" })));
  await user.keyboard("{Enter}");
  expect(command).toHaveBeenCalledExactlyOnceWith("quota_group_assign", {
    requestId: expect.any(String), groupId: "other", members: [member],
  }, "csrf");
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
});

it("retries a split assignment against its already created group and request ID", async () => {
  const command = vi.fn(async (..._args: unknown[]): Promise<unknown> => ({}))
    .mockResolvedValueOnce({ groupId: "new-quota" })
    .mockRejectedValueOnce(new Error("Temporary failure"));
  const { refresh } = open(command);
  const transfer = dataTransfer();
  fireEvent.dragStart(remoteRow(), { dataTransfer: transfer });
  const split = screen.getByText("拖到此处拆分为新额度组");
  fireEvent.dragOver(split, { dataTransfer: transfer });
  fireEvent.drop(split, { dataTransfer: transfer });
  const error = await screen.findByRole("alert");
  expect(error.textContent).toContain("Temporary failure");
  expect(command).toHaveBeenNthCalledWith(1, "quota_group_create", {
    requestId: expect.any(String), name: "gpt-5-codex · Windows lab", concurrencyLimit: 2,
  }, "csrf");
  expect(command).toHaveBeenNthCalledWith(2, "quota_group_assign", {
    requestId: expect.any(String), groupId: "new-quota", members: [member],
  }, "csrf");
  await userEvent.click(within(error).getByRole("button", { name: "重试" }));
  expect(command.mock.calls[2]).toEqual(command.mock.calls[1]);
  await waitFor(() => expect(refresh).toHaveBeenCalledTimes(2));
});
