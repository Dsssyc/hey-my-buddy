import { expect } from "@playwright/test";
import type { Snapshot } from "../src/types";
import { open, test } from "./preview";

const macroTask = "macro-11111111-1111-4111-8111-111111111111";

test.use({ locale: "en-US", colorScheme: "dark", reducedMotion: "reduce" });
test.beforeEach(async ({ context }, testInfo) => {
  await context.setExtraHTTPHeaders({ "X-HMB-Preview-Case": testInfo.testId });
});

test("renames the execution node and displays the five-part buddy name after refresh", async ({ page }) => {
  await open(page, "#settings");
  const nodes = page.getByRole("region", { name: "Execution nodes", exact: true });
  await expect(nodes).toContainText("Local node");
  await expect(nodes).toContainText("synthetic / synthetic");
  const alias = nodes.getByRole("textbox", { name: "Alias" });
  await alias.fill("Workshop");
  await nodes.getByRole("button", { name: "Save alias" }).click();
  await expect(nodes.getByRole("button", { name: "Save alias" })).toBeDisabled();
  await page.reload();
  await expect(alias).toHaveValue("Workshop");
  await page.goto("#buddies/router/routing");
  await expect(page.getByRole("link", { name: "Workshop / codex / openai / gpt-5-mini / high", exact: true })).toBeVisible();
  await page.goto(`#tasks/${macroTask}/preview-run-a1/2`);
  await expect(page.locator('[data-slot="execution-target"] dd')).toHaveText("Workshop · Local node");
});

test("publishes the model service limit with its immutable execution node ID", async ({ page }) => {
  await open(page, "#buddies/models");
  const snapshot = await (await page.request.get("/api/console")).json() as Snapshot;
  const nodeId = snapshot.executionNodes[0].nodeId;
  await page.getByRole("button", { name: "local / codex / openai / gpt-5-codex", exact: true }).click();
  await page.getByRole("spinbutton", { name: "Concurrency limit" }).fill("6");
  const reply = page.waitForResponse(response => response.url().endsWith("/api/command")
    && response.request().postDataJSON().operation === "user_policy_publish");
  await page.getByRole("button", { name: "Save", exact: true }).click();
  const saved = await reply;
  expect(saved.ok()).toBe(true);
  expect(saved.request().postDataJSON().params.modelServiceConcurrency).toEqual([
    { nodeId, harness: "codex", provider: "openai", model: "gpt-5-codex", limit: 6 },
  ]);
  await expect.poll(async () => {
    const current = await (await page.request.get("/api/console")).json() as Snapshot;
    return current.modelServiceConcurrency.find(row => row.nodeId === nodeId && row.model === "gpt-5-codex")?.limit;
  }).toBe(6);
});

test("shows the frozen execution target from a schema 45 task", async ({ page }) => {
  await open(page, `#tasks/${macroTask}/preview-run-a1/2`);
  const target = page.locator('[data-slot="execution-target"]');
  await expect(target.locator("dt")).toHaveText("Execution target");
  await expect(target.locator("dd")).toHaveText("local · Local node");
});
