import { cleanup, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { TooltipProvider } from "../components/ui/tooltip";
import type { ConsoleApi } from "../api";
import { concurrencyGroup, localNode } from "../node-fixtures";
import type { ConcurrencyGroup, GroupMember } from "../types";
import { ModelGroupControls } from "./ModelGroupPopover";
import { snapshot } from "./roles.testing";

afterEach(cleanup);

it("saves a custom limit on the model's existing group and can restore its default", async () => {
  const command = vi.fn(async () => ({}));
  const refresh = vi.fn(async () => null);
  const onNavigate = vi.fn();
  const member: GroupMember = { nodeId: localNode.nodeId, nodeAlias: localNode.alias, harness: "codex",
    provider: "openai", model: "gpt-5-codex", enabledEffortCount: 1 };
  const group = concurrencyGroup("model-service-group", { members: [member] });
  const drawer = (current: ConcurrencyGroup) => <TooltipProvider><ModelGroupControls
    member={member} concurrencyGroup={current} coolingGroup={undefined} coolingUntil={null}
    snapshot={snapshot({ extra: { concurrencyGroups: [current] } })} api={{ command } as unknown as ConsoleApi}
    refresh={refresh} canWrite onNavigate={onNavigate} /></TooltipProvider>;
  const { rerender } = render(drawer(group));
  const user = userEvent.setup();
  const meter = screen.getByRole("meter", { name: "并发组占用" });
  expect(meter.textContent).toBe("0 / 2");
  expect(meter.querySelector("[data-slot=concurrency-status-dot]")?.classList.contains("bg-live")).toBe(false);
  expect(meter.querySelector("[data-slot=concurrency-slot]")).toBeNull();
  const input = screen.getByRole("spinbutton", { name: "并发上限" });
  const save = screen.getByRole("button", { name: "保存上限" }) as HTMLButtonElement;
  expect(save.disabled).toBe(true);
  await user.type(input, "0");
  expect(save.disabled).toBe(true);
  await user.clear(input);
  await user.type(input, "4");
  await user.click(save);
  expect(command).toHaveBeenCalledExactlyOnceWith("concurrency_group_update",
    { groupId: group.groupId, concurrencyLimit: 4, requestId: expect.any(String) }, "csrf");
  await waitFor(() => expect(refresh).toHaveBeenCalledOnce());
  rerender(drawer({ ...group, limit: 4, effectiveLimit: 4 }));
  expect((input as HTMLInputElement).value).toBe("4");
  await user.clear(input);
  await user.click(save);
  expect(command).toHaveBeenLastCalledWith("concurrency_group_update",
    { groupId: group.groupId, concurrencyLimit: null, requestId: expect.any(String) }, "csrf");
  expect(onNavigate).not.toHaveBeenCalled();
});
