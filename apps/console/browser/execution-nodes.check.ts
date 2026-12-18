import { expect } from "@playwright/test";
import { open, test } from "./preview";

const macroTask = "macro-11111111-1111-4111-8111-111111111111";
const target = `#tasks/${macroTask}/preview-run-a1/2`;

test.use({ locale: "en-US", colorScheme: "dark", reducedMotion: "reduce" });

test("renames the local node, shows its original name, and leaves the local task header clear", async ({ page, context }, testInfo) => {
  await context.setExtraHTTPHeaders({ "X-HMB-Preview-Case": testInfo.testId });
  await open(page, "#settings");
  const nodes = page.getByRole("region", { name: "Execution nodes", exact: true });
  await expect(nodes).toContainText("Board relay unconfigured");
  await expect(nodes).toContainText("synthetic / synthetic");
  await expect(nodes.locator("[data-slot=node-declared-name]")).toContainText("local");
  const alias = nodes.getByRole("textbox", { name: "Alias" });
  await expect(alias).toHaveValue("");
  await expect(alias).toHaveAttribute("placeholder", "local");
  await alias.fill("Workshop");
  await nodes.getByRole("button", { name: "Save alias" }).click();
  await expect(nodes.getByRole("button", { name: "Save alias" })).toHaveAttribute("aria-disabled", "true");
  await page.reload();
  await expect(alias).toHaveValue("Workshop");
  await expect(nodes.getByRole("button", { name: "Reset to original" })).toBeVisible();
  await page.goto("#buddies/router/routing");
  await expect(page.getByRole("link", { name: "Workshop / codex / openai / gpt-5-mini / high", exact: true })).toBeVisible();
  await page.goto(target);
  await expect(page.locator('[data-slot="execution-target"]')).toHaveCount(0);
});

test.describe("configured network", () => {
  test.beforeEach(async ({ context }, testInfo) => {
    await context.setExtraHTTPHeaders({ "X-HMB-Preview-Case": `nodes-${testInfo.testId}` });
  });

  test("pairs, requests stop with the idle guard, and revokes a remote node", async ({ page }) => {
    await open(page, "#settings");
    const nodes = page.getByRole("region", { name: "Execution nodes", exact: true });
    await expect(nodes).toContainText("Board relay online");
    await expect(nodes).toContainText("bridge.synthetic.invalid");
    await expect(nodes.getByRole("listitem", { name: "Retired runner" })).toContainText("Revoked");
    const nodeId = "00000000-0000-4000-8000-000000000050";
    const token = "a".repeat(64);
    await nodes.getByRole("button", { name: "Pair node" }).click();
    const pair = page.getByRole("dialog", { name: "Pair node" });
    await pair.getByLabel("Node ID", { exact: true }).fill(nodeId);
    await pair.getByLabel("Node name").fill("Test runner");
    await pair.getByLabel("Relay route").fill(`hmb-node-${nodeId}`);
    await expect(pair.getByLabel("Pairing token")).toHaveAttribute("type", "password");
    await pair.getByLabel("Pairing token").fill(token);
    await pair.getByRole("button", { name: "Pair node" }).click();
    await expect(pair).toHaveCount(0);
    const remote = nodes.getByRole("listitem", { name: "Test runner" });
    await expect(remote).toContainText("Trusted");
    await expect(remote).not.toContainText(token);
    await remote.getByRole("button", { name: "Stop node" }).click();
    const stop = page.getByRole("dialog", { name: "Stop Test runner?" });
    await expect(stop.getByRole("checkbox", { name: "Only stop when idle" })).toBeChecked();
    await stop.getByRole("button", { name: "Stop node" }).click();
    await expect(nodes.getByRole("status").filter({ hasText: "Remote node stop requested." })).toBeVisible();
    await remote.getByRole("button", { name: "Revoke" }).click();
    await page.getByRole("dialog").getByRole("button", { name: "Revoke" }).click();
    await expect(remote).toContainText("Revoked");
    await expect(remote.getByRole("button", { name: "Stop node" })).toHaveCount(0);
  });

  test("scopes catalog and harnesses via shared single-node popover, hides remote paths, and displays a remote task's node alias", async ({ page }) => {
    await open(page, "#buddies/models");
    const models = page.getByRole("region", { name: "Models", exact: true });
    const model = (node: string) => models.getByRole("button", { name: `${node} / codex / openai / gpt-5-codex`, exact: true });
    await expect(model("local")).toBeVisible();
    await expect(model("Windows lab")).toHaveCount(0);
    // Compact model row keeps only occupancy meter on the right, without verbose concurrency group name text.
    const localRow = model("local").locator("..");
    await expect(localRow.locator("[data-slot=model-concurrency]")).not.toContainText("Codex subscription");
    await models.getByRole("button", { name: "Execution node scope: local" }).click();
    await page.getByRole("option", { name: /Windows lab/ }).click();
    await expect(model("local")).toHaveCount(0);
    await expect(model("Windows lab")).toBeVisible();
    await model("Windows lab").click();
    await expect(models.getByRole("region", { name: "Windows lab / codex / openai / gpt-5-codex", exact: true })
      .locator("[data-slot=model-concurrency-trigger]")).toContainText("Codex subscription");

    // Selected node persists when switching to Harnesses.
    await page.goto("#buddies/harness");
    const harnesses = page.getByRole("region", { name: "Harnesses", exact: true });
    await expect(harnesses.locator("[data-slot=harness-path]")).toHaveCount(0);
    await expect(harnesses.getByRole("button", { name: "Set path" })).toHaveCount(0);
    await expect(harnesses.locator("[data-slot=harness-source]").first()).toBeVisible();
    const checked = page.waitForResponse(response => response.url().endsWith("/api/command")
      && response.request().postDataJSON().operation === "capabilities");
    await harnesses.getByRole("button", { name: "Check all" }).click();
    expect((await checked).request().postDataJSON().params).toEqual({ refresh: true, nodeId: "00000000-0000-4000-8000-000000000046" });

    // Switching back to local restores local Set path control.
    await harnesses.getByRole("button", { name: "Execution node scope: Windows lab" }).click();
    await page.getByRole("option", { name: /\blocal\b/ }).click();
    await expect(harnesses.getByRole("button", { name: "Set path" }).first()).toBeVisible();

    await page.goto(target);
    await expect(page.locator('[data-slot="execution-target"] dd')).toHaveText("Windows lab");
  });
});

test.describe("node switch transition parity", () => {
  test.use({ locale: "en-US", colorScheme: "dark", viewport: { width: 1280, height: 900 }, reducedMotion: "no-preference" });
  test("animates Models and Harnesses with the same panel-fade-up transition on node switch, and skips it under reduced motion", async ({ page, context }, testInfo) => {
    await context.setExtraHTTPHeaders({ "X-HMB-Preview-Case": `nodes-${testInfo.testId}` });
    await open(page, "#buddies/models");
    const models = page.getByRole("region", { name: "Models", exact: true });
    await expect(models.locator("[data-slot=catalog-stage]")).toHaveCSS("animation-name", "none");
    await models.getByRole("button", { name: "Execution node scope: local" }).click();
    await page.getByRole("option", { name: /Windows lab/ }).click();
    await expect(models.locator("[data-slot=catalog-stage]")).toHaveCSS("animation-name", "panel-fade-up");

    await page.goto("#buddies/harness");
    const harnesses = page.getByRole("region", { name: "Harnesses", exact: true });
    await expect(harnesses.locator("[data-slot=harness-stage]")).toHaveCSS("animation-name", "none");
    await harnesses.getByRole("button", { name: "Execution node scope: Windows lab" }).click();
    await page.getByRole("option", { name: /\blocal\b/ }).click();
    await expect(harnesses.locator("[data-slot=harness-stage]")).toHaveCSS("animation-name", "panel-fade-up");

    await page.emulateMedia({ reducedMotion: "reduce" });
    await harnesses.getByRole("button", { name: "Execution node scope: local" }).click();
    await page.getByRole("option", { name: /Windows lab/ }).click();
    await expect(harnesses.locator("[data-slot=harness-stage]")).toHaveCSS("animation-name", "none");
  });
});
