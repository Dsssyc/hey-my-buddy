import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import i18n from "i18next";
import { afterEach, expect, it, vi } from "vitest";
import { ApiError, type ConsoleApi } from "../api";
import { TooltipProvider } from "../components/ui/tooltip";
import { ExecutionNodesSection } from "./ExecutionNodesSection";

const node = { nodeId: "node-local", alias: "local", isLocal: true, platform: "darwin", arch: "arm64",
  createdAt: "2026-11-01T00:00:00Z", updatedAt: "2026-11-01T00:00:00Z" };

afterEach(async () => { cleanup(); await i18n.changeLanguage("zh"); });

it.each([
  { language: "en", field: "Alias", save: "Save alias", error: "Another execution node already uses that alias." },
  { language: "zh", field: "别名", save: "保存别名", error: "该别名已被另一执行节点使用。" },
])("publishes a node rename and keeps a refused edit in $language", async ({ language, field, save, error }) => {
  await i18n.changeLanguage(language);
  const command = vi.fn()
    .mockRejectedValueOnce(new ApiError("ALIAS_CONFLICT", "Execution node aliases must be unique"))
    .mockResolvedValueOnce({ published: true, nodeSettings: 1 });
  const refresh = vi.fn(async () => {});
  const api = { command } as unknown as ConsoleApi;
  const section = (alias: string) => <TooltipProvider><ExecutionNodesSection api={api}
    csrfToken="fixture-csrf" nodes={[{ ...node, alias }]} refresh={refresh} unavailable={false} /></TooltipProvider>;
  const { rerender } = render(section(node.alias));
  const user = userEvent.setup();
  const input = screen.getByRole("textbox", { name: field });
  await user.clear(input);
  await user.type(input, "Workstation");
  await user.click(screen.getByRole("button", { name: save }));
  expect((await screen.findByRole("alert")).textContent).toBe(error);
  expect(refresh).not.toHaveBeenCalled();
  expect((input as HTMLInputElement).value).toBe("Workstation");
  await user.click(screen.getByRole("button", { name: save }));
  expect(command).toHaveBeenLastCalledWith("user_policy_publish", {
    commandId: expect.any(String), nodeSettings: [{ nodeId: node.nodeId, alias: "Workstation" }],
  }, "fixture-csrf");
  expect(refresh).toHaveBeenCalledOnce();
  rerender(section("Workstation"));
  expect((input as HTMLInputElement).value).toBe("Workstation");
});
