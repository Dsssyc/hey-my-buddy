import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import i18n from "i18next";
import { afterEach, expect, it, vi } from "vitest";
import { ApiError, type ConsoleApi } from "../api";
import { TooltipProvider } from "../components/ui/tooltip";
import { localNode as node, offlineNetwork, remoteNode } from "../node-fixtures";
import { ExecutionNodesSection } from "./ExecutionNodesSection";

afterEach(async () => { cleanup(); await i18n.changeLanguage("zh"); });

it.each([
  { language: "en", field: "Alias", save: "Save alias", reset: "Reset to original", error: "Another execution node already uses that alias." },
  { language: "zh", field: "别名", save: "保存别名", reset: "恢复原名", error: "该别名已被另一执行节点使用。" },
])("publishes, keeps refused, and clears a node alias in $language", async ({ language, field, save, reset, error }) => {
  await i18n.changeLanguage(language);
  const command = vi.fn()
    .mockRejectedValueOnce(new ApiError("ALIAS_CONFLICT", "Execution node aliases must be unique"))
    .mockResolvedValueOnce({ published: true, nodeSettings: 1 })
    .mockResolvedValueOnce({ published: true, nodeSettings: 1 });
  const refresh = vi.fn(async () => {});
  const api = { command } as unknown as ConsoleApi;
  const section = (userAlias: string | null) => <TooltipProvider><ExecutionNodesSection api={api}
    csrfToken="fixture-csrf" nodes={[{ ...node, userAlias, alias: userAlias ?? node.nodeName }]}
    network={offlineNetwork} refresh={refresh} unavailable={false} /></TooltipProvider>;
  const { rerender } = render(section(null));
  const user = userEvent.setup();
  const input = screen.getByRole<HTMLInputElement>("textbox", { name: field });
  expect(input.value).toBe("");
  expect(input.placeholder).toBe(node.nodeName);
  expect(screen.queryByRole("button", { name: reset })).toBeNull();
  await user.type(input, "Workstation");
  await user.click(screen.getByRole("button", { name: save }));
  expect((await screen.findByRole("alert")).textContent).toBe(error);
  expect(refresh).not.toHaveBeenCalled();
  expect(input.value).toBe("Workstation");
  await user.click(screen.getByRole("button", { name: save }));
  expect(command).toHaveBeenLastCalledWith("node_rename", { nodeId: node.nodeId, nodeAlias: "Workstation" }, "fixture-csrf");
  expect(refresh).toHaveBeenCalledOnce();
  rerender(section("Workstation"));
  expect(input.value).toBe("Workstation");
  await user.click(screen.getByRole("button", { name: reset }));
  expect(command).toHaveBeenLastCalledWith("node_rename", { nodeId: node.nodeId, nodeAlias: null }, "fixture-csrf");
  expect(refresh).toHaveBeenCalledTimes(2);
  rerender(section(null));
  expect(input.value).toBe("");
});

it("clears the pairing token on submission, including when pairing is refused, and supports optional alias", async () => {
  await i18n.changeLanguage("en");
  const command = vi.fn().mockRejectedValue(new ApiError("NODE_UNPAIRED", "Pairing failed"));
  const refresh = vi.fn(async () => {});
  const user = userEvent.setup();
  render(<TooltipProvider><ExecutionNodesSection api={{ command } as unknown as ConsoleApi}
    csrfToken="fixture-csrf" nodes={[node]} network={offlineNetwork} refresh={refresh} unavailable={false} /></TooltipProvider>);
  await user.click(screen.getByRole("button", { name: "Pair node" }));
  const dialog = within(screen.getByRole("dialog", { name: "Pair node" }));
  const tokenInput = dialog.getByLabelText<HTMLInputElement>("Pairing token");
  const token = "a".repeat(64);
  expect(tokenInput.type).toBe("password");
  await user.type(dialog.getByLabelText("Node ID"), remoteNode.nodeId);
  await user.type(dialog.getByLabelText("Node name"), remoteNode.nodeName);
  await user.type(dialog.getByLabelText("Relay route"), remoteNode.relayRoute!);
  await user.type(tokenInput, token);
  await user.click(dialog.getByRole("button", { name: "Pair node" }));
  expect(command).toHaveBeenCalledExactlyOnceWith("node_pair", {
    nodeId: remoteNode.nodeId, nodeName: remoteNode.nodeName, relayRoute: remoteNode.relayRoute, token,
  }, "fixture-csrf");
  await dialog.findByRole("alert");
  expect(tokenInput.value).toBe("");
  await user.type(dialog.getByLabelText("Custom alias (optional)"), "Lab PC");
  await user.type(tokenInput, token);
  await user.click(dialog.getByRole("button", { name: "Pair node" }));
  expect(command).toHaveBeenLastCalledWith("node_pair", {
    nodeId: remoteNode.nodeId, nodeName: remoteNode.nodeName, nodeAlias: "Lab PC", relayRoute: remoteNode.relayRoute, token,
  }, "fixture-csrf");
  await user.click(dialog.getByRole("button", { name: "Cancel" }));
  await user.click(screen.getByRole("button", { name: "Pair node" }));
  expect(screen.getByLabelText<HTMLInputElement>("Pairing token").value).toBe("");
  expect(refresh).not.toHaveBeenCalled();
});

it("confirms remote stop with an idle guard and confirms revoke separately", async () => {
  await i18n.changeLanguage("en");
  const command = vi.fn().mockResolvedValueOnce({ accepted: false, stopped: false })
    .mockResolvedValueOnce({ accepted: true, stopped: false }).mockResolvedValueOnce({});
  const refresh = vi.fn(async () => {});
  const user = userEvent.setup();
  render(<TooltipProvider><ExecutionNodesSection api={{ command } as unknown as ConsoleApi}
    csrfToken="fixture-csrf" nodes={[node, remoteNode]} network={offlineNetwork} refresh={refresh} unavailable={false} /></TooltipProvider>);
  await user.click(screen.getByRole("button", { name: "Stop node" }));
  const dialog = within(screen.getByRole("dialog", { name: "Stop Windows lab?" }));
  expect(command).not.toHaveBeenCalled();
  const idle = dialog.getByRole("checkbox", { name: "Only stop when idle" });
  expect(idle.getAttribute("aria-checked")).toBe("true");
  await user.click(dialog.getByRole("button", { name: "Stop node" }));
  expect(command).toHaveBeenNthCalledWith(1, "node_stop", { nodeId: remoteNode.nodeId, requireIdle: true }, "fixture-csrf");
  expect((await dialog.findByRole("alert")).textContent).toMatch(/refused to stop/);
  await user.click(idle);
  await user.click(dialog.getByRole("button", { name: "Stop node" }));
  expect(command).toHaveBeenNthCalledWith(2, "node_stop", { nodeId: remoteNode.nodeId, requireIdle: false }, "fixture-csrf");
  await waitFor(() => expect(screen.queryByRole("dialog")).toBeNull());
  expect(screen.getByText("Remote node stop requested.")).toBeTruthy();
  await user.click(screen.getByRole("button", { name: "Revoke" }));
  expect(command).toHaveBeenCalledTimes(2);
  await user.click(within(screen.getByRole("dialog", { name: "Revoke trust for Windows lab?" }))
    .getByRole("button", { name: "Revoke" }));
  expect(command).toHaveBeenNthCalledWith(3, "node_revoke", { nodeId: remoteNode.nodeId }, "fixture-csrf");
  await waitFor(() => expect(refresh).toHaveBeenCalledTimes(2));
});
