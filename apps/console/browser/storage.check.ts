import { expect } from "@playwright/test";
import { expectTextUncut, open, test } from "./preview";

for (const width of [1440, 390]) test.describe(`the upgrade rollback archive at ${width}px`, () => {
  test.use({ locale: "zh-CN", viewport: { width, height: 844 } });

  test("keeps the archive's purpose readable beside its size and protection", async ({ page }) => {
    await page.route("**/api/command", async route => {
      if (route.request().postDataJSON().operation !== "storage_plan") return route.fallback();
      const now = Date.now();
      await route.fulfill({ json: { ok: true, result: {
        planId: "synthetic-storage-plan",
        createdAt: new Date(now).toISOString(), expiresAt: new Date(now + 600_000).toISOString(),
        categories: [{ id: "backup", label: "上次升级之前的黑板", bytes: 5_242_880,
          reclaimableBytes: 0, count: 1, eligibleCount: 0, reasons: ["durable-record"] }],
        candidates: [], orphanProcesses: [],
      } } });
    });
    await open(page, "#settings");
    const storage = page.getByRole("region", { name: "存储", exact: true });
    await storage.getByRole("button", { name: "检查占用", exact: true }).click();
    const row = storage.getByRole("row").filter({ hasText: "备份" });
    await expect(row.getByRole("rowheader")).toHaveText("备份");
    await expect(row.getByRole("cell").nth(1)).toHaveText("5.0 MB");
    await expect(row.getByRole("cell").nth(2)).toHaveText("0 B");
    await expectTextUncut(row.locator("th, td, button"));
    await row.getByRole("cell").nth(2).getByText("0 B").hover();
    await expect(page.getByRole("tooltip")).toContainText("上次升级之前的黑板受保护");
  });
});

test("global storage measures local leftovers and leaves remote allocations read-only", async ({ page, context }, testInfo) => {
  await context.setExtraHTTPHeaders({ "X-HMB-Preview-Case": `storage-${testInfo.testId}` });
  await open(page, "#settings");
  const storage = page.getByRole("region", { name: "Storage", exact: true });
  await storage.getByRole("button", { name: "Check usage" }).click();
  const remote = storage.getByRole("row").filter({ hasText: "Remote macro workspaces" });
  await expect(remote.getByRole("cell").nth(1)).toHaveText("Not measured");
  await expect(remote.getByRole("cell").nth(2)).toHaveText("0 B");
  await expect(storage.getByRole("row", { name: /Inbound leftover workspaces/ })).toContainText("1.0 KB");
  await expect(storage.getByRole("row", { name: /Old repository caches/ })).toContainText("2.0 KB");
  await storage.getByRole("button", { name: "Reclaim…" }).click();
  const dialog = page.getByRole("dialog", { name: "Reclaim unused data" });
  await expect(dialog).toContainText("Inbound leftover workspaces");
  await expect(dialog).toContainText("Old repository caches");
  await expect(dialog).not.toContainText("Remote macro workspaces");
  await dialog.getByRole("button", { name: "Confirm reclamation" }).click();
  await expect(storage.getByText("Reclaimed 3.0 KB · Items 2")).toBeVisible();
});

test("a zero-byte inbound leftover can be confirmed and reclaimed", async ({ page }, testInfo) => {
  await page.route("**/api/command", async route => {
    const { operation, params } = route.request().postDataJSON();
    if (operation === "storage_plan") {
      const now = Date.now();
      return route.fulfill({ json: { ok: true, result: {
        planId: "synthetic-empty-plan", createdAt: new Date(now).toISOString(),
        expiresAt: new Date(now + 600_000).toISOString(),
        categories: [{ id: "inbound-workspaces", bytes: 0, reclaimableBytes: 0, count: 1,
          eligibleCount: 1, reasons: [] }],
        candidates: [], orphanProcesses: [],
      } } });
    }
    if (operation === "storage_apply") {
      expect(params).toMatchObject({ planId: "synthetic-empty-plan", confirm: true });
      return route.fulfill({ json: { ok: true, result: {
        planId: params.planId, commandId: params.commandId, complete: true, removedBytes: 0,
        removed: [{ id: "empty", path: "/synthetic-preview/work.removing", bytes: 0 }], skipped: [],
      } } });
    }
    await route.fallback();
  });
  await open(page, "#settings");
  const storage = page.getByRole("region", { name: "Storage", exact: true });
  await storage.getByRole("button", { name: "Check usage" }).click();
  await storage.getByRole("button", { name: "Reclaim…" }).click();
  const dialog = page.getByRole("dialog", { name: "Reclaim unused data" });
  await expect(dialog).toContainText("Inbound leftover workspaces (1): 0 B");
  await dialog.screenshot({ path: testInfo.outputPath("empty-inbound-reclamation.png") });
  await dialog.getByRole("button", { name: "Confirm reclamation" }).click();
  await expect(storage.getByText("Reclaimed 0 B · Items 1")).toBeVisible();
});
