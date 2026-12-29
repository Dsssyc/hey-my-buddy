import { expect, type Request } from "@playwright/test";
import { expectNoSidewaysScroll, open, test } from "./preview";

const macro = "macro-99999999-9999-4999-8999-999999999999";
const timelineRoute = `/api/macro-tasks/${macro}/timeline`;
const windows = "00000000-0000-4000-8000-000000000046";
const gpu = "00000000-0000-4000-8000-000000000051";
const command = (request: Request, operation: string) =>
  new URL(request.url()).pathname === "/api/command" && request.postDataJSON().operation === operation;

test.use({ locale: "zh-CN", colorScheme: "dark", reducedMotion: "reduce" });

test("measures only on expansion and clears one node at a time with its own receipt", async ({ page, context }, testInfo) => {
  await context.setExtraHTTPHeaders({ "X-HMB-Preview-Case": `storage-${testInfo.testId}` });
  const plans: { macroTaskId: string; nodeId?: string }[] = [];
  const applies: { planId: string; commandId: string }[] = [];
  page.on("request", request => {
    if (command(request, "storage_plan")) plans.push(request.postDataJSON().params);
    if (command(request, "storage_apply")) applies.push(request.postDataJSON().params);
  });
  await open(page, `#tasks/${macro}`);
  const trigger = page.getByRole("button", { name: "远端工作区 · 2" });
  await expect(trigger).toBeVisible();
  expect(plans).toEqual([]);

  const history = async () => {
    const timeline = await (await page.request.get(timelineRoute)).json();
    const workflow = await (await page.request.get("/api/tasks/preview-run-macro")).json();
    const session = await (await page.request.get("/api/tasks/preview-run-macro/attempts/att-preview-run-macro/session")).json();
    return { summary: timeline.macroTask, rows: timeline.rows, spans: timeline.spans, events: timeline.events, workflow, session };
  };
  const before = await history();
  expect(before.session).toHaveProperty("events");
  await trigger.click();
  const popover = page.getByRole("dialog", { name: "远端工作区", exact: true });
  const clear = (name: string) => popover.getByRole("listitem").filter({ hasText: name })
    .getByRole("button", { name: "清空远端工作区" });
  await expect(popover.getByText("2.0 MB", { exact: true })).toBeVisible();
  expect(plans).toEqual([{ macroTaskId: macro }]);
  await clear("Singapore GPU").click();
  const modal = page.getByRole("dialog", { name: "清空远端工作区" });
  await expect(modal).toContainText("Singapore GPU");
  await expect(modal).toContainText("原位置缺失（可能已手动删除或移走） · 0 B");
  await expect(modal).toContainText("会话记录会完整保留");
  await expect(modal).toContainText("文件也将一并删除");
  expect(plans).toEqual([{ macroTaskId: macro }, { macroTaskId: macro, nodeId: gpu }]);
  expect(applies).toEqual([]);
  await expect(modal.getByRole("button", { name: "取消" })).toBeFocused();
  await modal.getByRole("button", { name: "确认清空" }).click();
  const single = page.getByRole("button", { name: "远端工作区 · 1" });
  await expect(single).toBeVisible();
  expect(await history()).toEqual(before);

  // The first reply is lost after the preview completed the clear. Replay recovers its receipt.
  await page.route("**/api/command", async route => {
    if (!command(route.request(), "storage_apply") || applies.length !== 2) return route.fallback();
    const cleared = await route.fetch();
    expect(cleared.ok()).toBe(true);
    await route.fulfill({ json: { ok: false, error: { code: "STORAGE_INCOMPLETE", message: "Synthetic lost reply" } } });
  });
  if (!await popover.isVisible()) await single.click();
  else await popover.getByRole("button", { name: "重新测量" }).click();
  await clear("Windows lab").click();
  await expect(modal).toContainText("测量于");
  const planCount = plans.length;
  expect(plans.at(-1)).toEqual({ macroTaskId: macro });
  await modal.getByRole("button", { name: "确认清空" }).click();
  await expect(modal.getByText(/清理未完成/)).toBeVisible();
  await modal.getByRole("button", { name: "重试同一请求" }).click();
  await expect(modal).toHaveCount(0);
  await expect(page.locator('[data-slot="macro-overview-facts"]').getByRole("button", { name: /^远端工作区/ })).toHaveCount(0);
  expect(applies[2]).toEqual(applies[1]);
  expect(plans).toHaveLength(planCount);
  expect(await history()).toEqual(before);
});

test("a changed workspace requires another measurement and confirmation", async ({ page, context }, testInfo) => {
  await page.setViewportSize({ width: 390, height: 844 });
  await context.setExtraHTTPHeaders({ "X-HMB-Preview-Case": `storage-${testInfo.testId}` });
  await page.route("**/api/command", async route => {
    if (!command(route.request(), "storage_apply")) return route.fallback();
    const { planId } = route.request().postDataJSON().params;
    const ws = "ws-00000000000000000000000000000002";
    await route.fulfill({ json: { ok: true, result: { planId, removedBytes: 0, removed: [], complete: true,
      skipped: [{ id: ws, workspaceId: ws, nodeId: windows, macroTaskId: macro, reasons: ["workspace-changed-replan"] }] } } });
  });
  await open(page, `#tasks/${macro}`);
  await page.getByRole("button", { name: "远端工作区 · 2" }).click();
  const popover = page.getByRole("dialog", { name: "远端工作区", exact: true });
  const clear = popover.getByRole("listitem").filter({ hasText: "Windows lab" }).getByRole("button", { name: "清空远端工作区" });
  await clear.click();
  await page.getByRole("dialog", { name: "清空远端工作区" }).getByRole("button", { name: "确认清空" }).click();
  await expect(popover.getByRole("alert")).toHaveText("工作区已变化，请重新测量后再清空。");
  await expect(clear).toHaveCount(0);
  await popover.getByRole("button", { name: "重新测量" }).click();
  await expect(clear).toBeVisible();
  await expectNoSidewaysScroll(page);
});

test("directory turns retain fixed results and retired projects keep their label", async ({ page }) => {
  const folder = page.locator('[data-slot="macro-overview-facts"]');
  const pane = page.locator('[data-slot="detail-pane"]');
  await open(page, `#tasks/${macro}/preview-run-macro/2`);
  for (const [group, run, checkout, copy] of [
    [macro, "preview-run-macro", "macro", "宏任务共享工作区"],
    ["run:preview-run-scratch", "preview-run-scratch", "scratch", "验收或取消微任务前带回或保存"],
    ["run:preview-run-retired-remote", "preview-run-retired-remote", "none", "历史远端微任务"],
  ]) {
    await page.goto(`#tasks/${group}/${run}/2`);
    await expect(pane.getByRole("group", { name: "检出", exact: true })).toContainText(checkout);
    await expect(pane.getByRole("group", { name: "固定结果", exact: true })).toBeVisible();
    await expect(pane.getByRole("group", { name: "改动位置", exact: true })).toContainText(copy);
    await expect(pane.getByRole("group", { name: "工作目录", exact: true })).toHaveCount(0);
    if (checkout === "none") {
      await expect(folder).toContainText("历史远端任务 · 54ab");
      await expect(page.locator('[data-slot="macro-list"]')).toContainText("历史远端任务 · 54ab");
      await page.goto(`#tasks/${group}/${run}/1`);
      await expect(pane.getByRole("group", { name: "项目", exact: true })).toContainText("历史远端任务 · 54ab");
      await expect(pane.getByRole("group", { name: "工作目录", exact: true })).toHaveCount(0);
    }
    await expectNoSidewaysScroll(page);
  }
});
