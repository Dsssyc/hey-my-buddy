import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import type { ConsoleApi } from "../api";
import { autostartFromSource, autostartOff } from "../autostart-fixtures";
import { TooltipProvider } from "../components/ui/tooltip";
import type { AutostartStatus } from "../types";
import { AutostartSection } from "./AutostartSection";

afterEach(cleanup);

const enabled = { ...autostartOff, enabled: true, upToDate: true };
const drifted = { ...enabled, upToDate: false };
const toggle = () => screen.getByRole("switch", { name: "登录时自动启动" });
const sync = () => screen.getByRole("button", { name: "同步路径" });
const expectChecked = (value: boolean) => expect(toggle().getAttribute("aria-checked")).toBe(String(value));

function deferredStatus() {
  let resolve!: (status: AutostartStatus) => void;
  const promise = new Promise<AutostartStatus>(done => { resolve = done; });
  return { promise, resolve };
}

function setup(status: AutostartStatus = autostartOff, active = true) {
  const autostart = vi.fn<ConsoleApi["autostart"]>().mockResolvedValue(status);
  const command = vi.fn().mockImplementation(async (_operation, params: { enabled: boolean }) => {
    const saved = params.enabled ? enabled : autostartOff;
    autostart.mockResolvedValue(saved);
    return saved;
  });
  const props = { api: { autostart, command } as unknown as ConsoleApi, csrfToken: "fixture-csrf", active, unavailable: false };
  const section = (next: Partial<typeof props> = {}) => <TooltipProvider><AutostartSection {...props} {...next} /></TooltipProvider>;
  const view = render(section());
  return { autostart, command, user: userEvent.setup(), rerender: (next: Partial<typeof props>) => view.rerender(section(next)) };
}

it("reads on every visit and on focus only while Settings is active", async () => {
  const { autostart, rerender } = setup(autostartOff, false);
  fireEvent.focus(window);
  expect(autostart).not.toHaveBeenCalled();
  rerender({ active: true });
  expect(autostart).toHaveBeenCalledTimes(1);
  await screen.findByText(autostartOff.location!);

  autostart.mockResolvedValue(enabled);
  fireEvent.focus(window);
  await waitFor(() => expectChecked(true));
  expect(autostart).toHaveBeenCalledTimes(2);

  rerender({ active: false });
  fireEvent.focus(window);
  expect(autostart).toHaveBeenCalledTimes(2);
  autostart.mockResolvedValue(autostartOff);
  rerender({ active: true });
  await waitFor(() => expectChecked(false));
  expect(autostart).toHaveBeenCalledTimes(3);
});

it("keeps the POST result when an older GET completes while the post-write read is pending", async () => {
  const { autostart, command, user } = setup();
  await screen.findByText(autostartOff.location!);
  const oldRead = deferredStatus();
  const newRead = deferredStatus();
  autostart.mockReturnValueOnce(oldRead.promise).mockReturnValueOnce(newRead.promise);
  fireEvent.focus(window);
  await user.click(toggle());
  expect(command).toHaveBeenCalledWith("autostart_set", { enabled: true }, "fixture-csrf");
  expect(autostart).toHaveBeenCalledTimes(3);
  expectChecked(true);
  await act(async () => oldRead.resolve(autostartOff));
  expectChecked(true);
  await act(async () => newRead.resolve(drifted));
  expect(sync()).toBeTruthy();
});

it("enables and disables autostart and reports each confirmed result", async () => {
  const { autostart, command, user } = setup();
  await screen.findByText(autostartOff.location!);
  await user.click(toggle());
  const notice = await screen.findByRole("status");
  expect(notice.textContent).toBe("已启用登录自启。");
  expect(notice.querySelector('[data-kind="done"]')).toBeTruthy();
  expectChecked(true);
  await user.click(toggle());
  expect((await screen.findByRole("status")).textContent).toBe("已停用登录自启。");
  expectChecked(false);
  expect(command.mock.calls).toEqual([
    ["autostart_set", { enabled: true }, "fixture-csrf"],
    ["autostart_set", { enabled: false }, "fixture-csrf"],
  ]);
  expect(autostart).toHaveBeenCalledTimes(3);
});

it("syncs the path of an enabled registration without turning it off", async () => {
  const { command, user } = setup(drifted);
  await user.click(await screen.findByRole("button", { name: "同步路径" }));
  expect(command).toHaveBeenCalledWith("autostart_set", { enabled: true }, "fixture-csrf");
  expect((await screen.findByRole("status")).textContent).toBe("已同步登录自启路径。");
  expectChecked(true);
  expect(screen.queryByRole("button", { name: "同步路径" })).toBeNull();
});

it("lets the user restore autostart after the operating system disables it", async () => {
  const { autostart, command, user } = setup({ ...autostartOff, reason: "os-disabled", upToDate: true });
  const reason = await screen.findByText(/系统设置或任务管理器已停用/);
  expectChecked(false);
  expect(toggle().hasAttribute("aria-disabled")).toBe(false);
  await user.click(toggle());
  expect(command).toHaveBeenCalledWith("autostart_set", { enabled: true }, "fixture-csrf");
  expect(autostart).toHaveBeenCalledTimes(2);
  expectChecked(true);
  expect(reason.isConnected).toBe(false);
});

it("shows when the operating-system status could not be confirmed", async () => {
  setup({ ...autostartOff, reason: "os-state-unknown" });
  expect(await screen.findByText("无法确认操作系统中的登录自启状态。")).toBeTruthy();
  expect(screen.queryByRole("button", { name: "同步路径" })).toBeNull();
});

it("alerts on registration ownership conflicts and prevents a write", async () => {
  const { command, user } = setup({ ...autostartOff, reason: "conflict" });
  const alert = await screen.findByRole("alert");
  expect(alert.textContent).toContain("归属与当前安装冲突");
  expect(toggle().getAttribute("aria-disabled")).toBe("true");
  expect(toggle().getAttribute("aria-description")).toBe(alert.textContent);
  await user.click(toggle());
  expect(command).not.toHaveBeenCalled();
});

it.each([
  ["source-mode", "源码模式下无法使用登录自启。"],
  ["non-default-state", "登录自启要求使用默认的本机安装路径。"],
  ["not-installed", "请先安装 hey-my-buddy，再启用登录自启。"],
  ["systemd-user-unavailable", "systemd 用户管理器不可用。"],
  ["unsupported-platform", "当前平台不支持登录自启。"],
] as const)("explains unavailability due to %s and prevents a write", async (reason, message) => {
  const { command, user } = setup({ ...autostartFromSource, reason });
  expect(await screen.findByText(message)).toBeTruthy();
  expect(toggle().getAttribute("aria-disabled")).toBe("true");
  expect(toggle().getAttribute("aria-description")).toBe(message);
  expect(toggle().hasAttribute("disabled")).toBe(false);
  await user.click(toggle());
  expect(command).not.toHaveBeenCalled();
});

it("blocks the switch and sync button when offline or without write access", async () => {
  const { command, rerender, user } = setup(drifted);
  await screen.findByRole("button", { name: "同步路径" });
  rerender({ unavailable: true });
  for (const control of [toggle(), sync()]) {
    expect(control.getAttribute("aria-disabled")).toBe("true");
    expect(control.getAttribute("aria-description")).toBe("连接中断或当前浏览器无权修改。");
    await user.click(control);
  }
  expect(command).not.toHaveBeenCalled();
});

it("blocks both controls and ignores focus reads while a write is in flight", async () => {
  const { autostart, command, user } = setup(drifted);
  const write = deferredStatus();
  command.mockReturnValueOnce(write.promise);
  await user.click(await screen.findByRole("button", { name: "同步路径" }));
  for (const control of [toggle(), sync()]) {
    expect(control.getAttribute("aria-disabled")).toBe("true");
    expect(control.getAttribute("aria-description")).toBe("正在保存登录自启设置。");
    await user.click(control);
  }
  autostart.mockResolvedValueOnce(autostartOff).mockResolvedValue(enabled);
  await act(async () => fireEvent.focus(window));
  expect(autostart).toHaveBeenCalledTimes(2);
  expectChecked(true);
  expect(command).toHaveBeenCalledTimes(1);
  await act(async () => write.resolve(enabled));
  expect(toggle().hasAttribute("aria-disabled")).toBe(false);
});

it("reports read errors and clears them after a successful focus refresh", async () => {
  const { autostart, rerender } = setup(autostartOff, false);
  autostart.mockRejectedValueOnce(new Error("read refused"));
  rerender({ active: true });
  const alert = await screen.findByRole("alert");
  expect(alert.textContent).toBe("无法读取登录自启状态：read refused");
  expect(alert.querySelector('[data-kind="fail"]')).toBeTruthy();
  expect(toggle().getAttribute("aria-disabled")).toBe("true");
  await act(async () => fireEvent.focus(window));
  expect(screen.queryByRole("alert")).toBeNull();
  expect(toggle().hasAttribute("aria-disabled")).toBe(false);
});

it.each([
  ["refused reply", () => Promise.reject(new Error("write refused")), "write refused"],
  ["malformed reply", async () => ({ ...enabled, enabled: "true" }), "登录自启状态无法识别"],
] as const)("reports a %s and keeps the confirmed setting", async (_name, reply, message) => {
  const { autostart, command, user } = setup();
  command.mockImplementationOnce(reply);
  await screen.findByText(autostartOff.location!);
  await user.click(toggle());
  const alert = await screen.findByRole("alert");
  expect(alert.textContent).toContain(`无法保存登录自启设置：${message}`);
  expect(alert.querySelector('[data-kind="fail"]')).toBeTruthy();
  expectChecked(false);
  expect(autostart).toHaveBeenCalledTimes(1);
});
