import { expect, type Page } from "@playwright/test";
import { expectNoSidewaysScroll, expectTextUncut, expectWholeAndApart, open, openNodes, test } from "./preview";

const macroTask = "macro-11111111-1111-4111-8111-111111111111";
const target = `#tasks/${macroTask}/preview-run-a1/2`;
const windows = "00000000-0000-4000-8000-000000000046";
const node = (page: Page, id: string) => page.locator(`[data-mesh-target="${id}"]`);
const command = (page: Page, operation: string) => page.waitForResponse(response =>
  new URL(response.url()).pathname === "/api/command" && response.request().postDataJSON().operation === operation);

test.use({ locale: "en-US", colorScheme: "dark", reducedMotion: "reduce" });

test("centres the local node, exposes onboarding and saves its alias through Nodes", async ({ page, context }, testInfo) => {
  const { inspector, canvas, stage } = await openNodes(page, context, testInfo.testId, false);
  await expect(stage.getByRole("heading", { name: "Single-node mode" })).toBeVisible();
  const local = node(page, "local");
  const [frame, localBox] = await Promise.all([canvas.boundingBox(), local.boundingBox()]);
  expect(Math.abs(frame!.x + frame!.width / 2 - localBox!.x - localBox!.width / 2)).toBeLessThan(1);
  await expect(canvas.locator("[data-mesh-kind=ghost] [data-mesh-frame]")).toHaveCount(2);
  await expect(canvas.locator("[data-mesh-pill]")).toHaveCount(0);
  await node(page, "join").focus();
  await page.keyboard.press("Space");
  await expect(inspector.getByRole("textbox", { name: "Mesh link or pairing ticket" })).toBeFocused();
  await local.press("Enter");
  const alias = inspector.getByRole("textbox", { name: "Alias" });
  await alias.fill("Workshop");
  await inspector.getByRole("button", { name: "Save alias" }).click();
  await expect(local).toHaveAccessibleName("Workshop · Local");
  await page.reload();
  await expect(alias).toHaveValue("Workshop");
  await page.goto(target);
  await expect(page.locator('[data-slot="execution-target"]')).toHaveCount(0);
});

test("configures a Bridge and shares a one-line mesh link and pairing ticket", async ({ page, context }, testInfo) => {
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  const { inspector, canvas, stage } = await openNodes(page, context, testInfo.testId, false);
  await stage.locator("header").getByRole("button", { name: "Configure Bridge" }).click();
  await inspector.getByRole("textbox", { name: "Bridge URL" }).fill("https://bridge-new.synthetic.invalid");
  await inspector.getByLabel("Bridge token").fill("synthetic-token");
  await inspector.getByLabel("Cluster secret (optional)").fill("a".repeat(64));
  const configure = command(page, "mesh_configure");
  await inspector.getByRole("button", { name: "Apply Bridge settings" }).click();
  expect((await configure).request().postDataJSON().params).toEqual({
    network: { bridge: "https://bridge-new.synthetic.invalid", bridgeToken: "synthetic-token", clusterSecret: "a".repeat(64) },
  });
  await expect(canvas.getByRole("button", { name: "c4 Bridge", exact: true })).toBeVisible();
  await expect(inspector.getByLabel("Bridge token")).toHaveValue("");
  await stage.getByRole("button", { name: "Copy mesh link" }).click();
  const meshLink = inspector.getByRole("textbox", { name: "Mesh link", exact: true });
  await expect(meshLink).toHaveValue(/^hmb-mesh:\/\/[\w-]+$/);
  await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toBe(await meshLink.inputValue());
  await inspector.getByRole("checkbox", { name: "Include mesh configuration" }).uncheck();
  const invite = command(page, "mesh_invite");
  await stage.getByRole("button", { name: "Generate 10-minute ticket" }).click();
  expect((await invite).request().postDataJSON().params).toEqual({ includeMesh: false });
  await expect(inspector.getByRole("textbox", { name: "Pairing ticket" })).toHaveValue(/^hmb-pair:\/\/[\w-]+$/);
});

for (const [theme, language] of [["dark", "en-US"], ["light", "zh-CN"]] as const) {
  test.describe(`mesh geometry in ${theme} and ${language}`, () => {
    test.use({ colorScheme: theme, locale: language, viewport: { width: 1440, height: 850 } });

    test("routes true transport curves, separates all labels and frames, and resets pointer changes", async ({ page, context }, testInfo) => {
      const { canvas, inspector } = await openNodes(page, context, testInfo.testId, true);
      await expect(page.locator("html")).toHaveAttribute("data-theme", theme);
      await expect(inspector).toHaveCSS("border-radius", "0px");
      await expect(canvas.locator("polygon[data-mesh-frame]")).toHaveCount(1);
      await expect(canvas.locator("rect[data-mesh-frame][rx='6']")).toHaveCount(6);
      await expect(canvas.locator("[data-mesh-pill]")).toHaveText(["38.2 ms · Bridge", "1.4 ms · P2P", "SAS 482 917"]);
      await expectWholeAndApart(canvas, canvas.locator("[data-mesh-frame], [data-mesh-pill] rect"));
      const connection = await canvas.evaluate(svg => {
        const center = (id: string) => {
          const { e: x, f: y } = (svg.querySelector(`[data-mesh-target="${id}"]`) as SVGGElement).transform.baseVal.getItem(0).matrix;
          return [x, y];
        };
        const links = Array.from(svg.querySelectorAll<SVGPathElement>("[data-link]")).map(path => {
          const first = path.getPointAtLength(0);
          const last = path.getPointAtLength(path.getTotalLength());
          const style = getComputedStyle(path);
          return { kind: path.dataset.link, from: [first.x, first.y], to: [last.x, last.y], peer: path.dataset.peer,
            stroke: style.stroke, dash: style.strokeDasharray, isCurve: path.getAttribute("d")!.includes(" Q ") };
        });
        return { local: center("local"), bridge: center("bridge"), links };
      });
      const p2p = connection.links.find(link => link.kind === "p2p")!;
      const uplink = connection.links.find(link => link.kind === "bridge-uplink")!;
      const relay = connection.links.find(link => link.kind === "bridge")!;
      expect(p2p).toMatchObject({ from: connection.local, peer: `node:${windows}`, dash: "none", isCurve: true });
      expect(uplink.from).toEqual(connection.local);
      expect(uplink.to).toEqual(connection.bridge);
      expect(relay.from).toEqual(connection.bridge);
      expect(relay.dash).toBe("none");
      expect(p2p.stroke).not.toBe(relay.stroke);
      expect(connection.links.find(link => link.kind === "offline")!.dash).not.toBe("none");
      await expect(canvas.locator("animateMotion")).toHaveCount(0);

      const remote = node(page, `node:${windows}`);
      await remote.focus();
      await page.keyboard.press("Enter");
      await expect(inspector.getByRole("heading", { name: "Windows lab" })).toBeVisible();
      const before = await remote.getAttribute("transform");
      const rect = await remote.boundingBox();
      await page.mouse.move(rect!.x + rect!.width / 2, rect!.y + rect!.height / 2);
      await page.mouse.down();
      await page.mouse.move(rect!.x + rect!.width / 2 + 23, rect!.y + rect!.height / 2 + 12, { steps: 5 });
      await page.mouse.up();
      await expect(remote).not.toHaveAttribute("transform", before!);
      await expectWholeAndApart(canvas, canvas.locator("[data-mesh-frame], [data-mesh-pill] rect"));
      const camera = canvas.locator("[data-mesh-camera]");
      const beforeZoom = await camera.getAttribute("transform");
      await canvas.press("ArrowRight");
      await expect(camera).not.toHaveAttribute("transform", beforeZoom!);
      const panned = await camera.getAttribute("transform");
      await page.getByRole("button", { name: language === "zh-CN" ? "放大" : "Zoom in" }).click();
      await expect(camera).not.toHaveAttribute("transform", panned!);
      await expect(camera).not.toHaveAttribute("transform", beforeZoom!);
      await page.getByRole("button", { name: language === "zh-CN" ? "复位视图" : "Reset view" }).click();
      await expect(remote).toHaveAttribute("transform", before!);
      await expect(camera).toHaveAttribute("transform", beforeZoom!);
      await expectNoSidewaysScroll(page);
    });
  });
}

test("keeps cards legible on a narrow phone, can fit the mesh, and follows reduced motion", async ({ page, context }, testInfo) => {
  await page.setViewportSize({ width: 390, height: 780 });
  await page.emulateMedia({ reducedMotion: "no-preference" });
  const { canvas, inspector } = await openNodes(page, context, testInfo.testId, true);
  await expect(canvas.locator('g[data-mesh-kind=p2p] animateMotion')).toHaveCount(2);
  await expect(canvas.locator(".mesh-sas-ring")).toHaveCSS("animation-name", "mesh-pulse");
  await expectTextUncut(page.getByRole("banner").first().locator("a, p"));
  const local = await node(page, "local").boundingBox();
  expect(local!.width).toBeGreaterThan(170);
  await node(page, `node:${windows}`).focus();
  await page.keyboard.press("Space");
  await expect(inspector.getByRole("heading", { name: "Windows lab" })).toBeVisible();
  await page.getByRole("button", { name: "Fit all nodes" }).click();
  await expectWholeAndApart(canvas, canvas.locator("[data-mesh-frame], [data-mesh-pill] rect"));
  await page.emulateMedia({ reducedMotion: "reduce" });
  await expect(canvas.locator("animateMotion, .mesh-sas-ring")).toHaveCount(0);
  await expectNoSidewaysScroll(page);
});

test("approves a six-digit incoming request and clears the tab indicator on the mutation read", async ({ page, context }, testInfo) => {
  const { inspector, canvas } = await openNodes(page, context, testInfo.testId, true);
  const badge = page.locator("[data-slot=pending-pairings]");
  await expect(badge).toHaveText("1");
  const request = canvas.getByRole("button", { name: /Studio laptop/ });
  await request.press("Enter");
  await expect(inspector.locator("[data-slot=node-sas] strong")).toHaveText("482 917");
  await expect(inspector.getByText("Bidirectional", { exact: true })).toBeVisible();
  const approved = command(page, "mesh_approve");
  await inspector.getByRole("button", { name: "Confirm code and approve" }).click();
  const response = await approved;
  expect(response.ok()).toBe(true);
  expect(response.request().postDataJSON().params).toEqual({ requestId: "00000000-0000-4000-8000-000000000056" });
  await expect(badge).toHaveCount(0);
  await expect(request).toHaveCount(0);
});

test("requests an inbound stop and shows draining authorization without claiming the execution stopped", async ({ page, context }, testInfo) => {
  const { inspector } = await openNodes(page, context, testInfo.testId, true);
  const running = inspector.getByRole("listitem").filter({ hasText: "Running" });
  await running.getByRole("button", { name: "Stop execution", exact: true }).click();
  const confirm = page.getByRole("dialog", { name: "Stop this inbound execution?" });
  const stopped = command(page, "inbound_stop");
  await confirm.getByRole("button", { name: "Stop execution", exact: true }).click();
  expect((await stopped).ok()).toBe(true);
  await expect(inspector.getByText("Stop requested", { exact: true })).toBeVisible();
  const revoked = command(page, "inbound_revoke");
  await inspector.getByRole("button", { name: "Revoke inbound", exact: true }).click();
  expect((await revoked).ok()).toBe(true);
  await expect(inspector.getByText("Revoked · Draining · 1 active")).toBeVisible();
  await expect(inspector.getByText("Stop requested", { exact: true })).toBeVisible();
});

test("starts one-way discovery pairing and finishes it after the peer approves", async ({ page, context }, testInfo) => {
  const { inspector, canvas } = await openNodes(page, context, testInfo.testId, true);
  const discovered = canvas.getByRole("button", { name: "Dev VM · Discovered" });
  await discovered.press("Enter");
  await expect(inspector.getByRole("radio", { name: "Bidirectional" })).toBeChecked();
  await inspector.getByRole("radio", { name: "One-way" }).click();
  const request = command(page, "mesh_pair");
  await inspector.getByRole("button", { name: "Start pairing" }).click();
  expect((await request).request().postDataJSON().params).toEqual({
    target: "hmb-pair-00000000-0000-4000-8000-000000000053", bidirectional: false,
  });
  await expect(inspector.locator("[data-slot=node-sas] strong")).toHaveText("731 049");
  await expect(canvas.getByRole("button", { name: "Dev VM · Shared account" })).toBeVisible({ timeout: 12_000 });
  await expect(page.getByRole("status").filter({ hasText: "Paired with Dev VM." })).toBeVisible();
});

test("previews exact cross-node services, splits on confirmation and opens that node’s Models", async ({ page, context }, testInfo) => {
  const { inspector } = await openNodes(page, context, testInfo.testId, true);
  await node(page, `node:${windows}`).press("Enter");
  await expect(inspector.getByText("1.4 ms", { exact: true })).toBeVisible();
  const preview = command(page, "node_account_scope");
  await inspector.getByRole("radio", { name: "Separate account" }).click();
  expect((await preview).request().postDataJSON().params).toEqual({ nodeId: windows, accountScope: "separate", preview: true });
  const dialog = page.getByRole("dialog", { name: "Switch to a separate account" });
  const services = dialog.getByRole("list", { name: "Affected model services" });
  await expect(services.getByRole("listitem")).toHaveCount(1);
  await expect(services).toContainText("gpt-5-codex");
  await expect(services).toContainText("codex / openai");
  await expect(services).toContainText("Codex subscription");
  await expect(dialog.getByRole("button", { name: "Keep existing groups" })).toBeEnabled();
  const applied = command(page, "node_account_scope");
  await dialog.getByRole("button", { name: "Split listed services" }).click();
  expect((await applied).request().postDataJSON().params).toEqual({ nodeId: windows, accountScope: "separate", splitExisting: true });
  await expect(inspector.getByRole("radio", { name: "Separate account" })).toBeChecked();
  await inspector.getByRole("link", { name: "Manage this node’s buddies" }).click();
  await expect(page).toHaveURL(new RegExp(`#buddies/models/node/${windows}$`));
  await expect(page.getByRole("button", { name: "Execution node scope: Windows lab" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Windows lab / codex / openai / gpt-5-codex", exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "local / codex / openai / gpt-5-codex", exact: true })).toHaveCount(0);
});

test("locks only enablement when a paired node goes offline", async ({ page, context }, testInfo) => {
  await page.route("**/api/nodes/live", async route => {
    const response = await route.fetch();
    const body = await response.json();
    const peer = body.network.peers.find((row: { nodeId: string }) => row.nodeId === windows);
    Object.assign(peer, { status: "Dead", selectedPath: null });
    await route.fulfill({ response, json: body });
  });
  const { inspector } = await openNodes(page, context, testInfo.testId, true);
  await node(page, `node:${windows}`).press("Enter");
  await expect(inspector.getByText("Offline", { exact: true }).first()).toBeVisible();
  await inspector.getByRole("link", { name: "Manage this node’s buddies" }).click();
  await page.getByRole("button", { name: "Windows lab / codex / openai / gpt-5-codex", exact: true }).click();
  const drawer = page.locator("[data-slot=model-drawer]");
  const enable = drawer.getByRole("switch", { name: /^Enable high$/ });
  await expect(enable).toHaveAttribute("aria-disabled", "true");
  const checked = await enable.getAttribute("aria-checked");
  await enable.focus();
  await page.keyboard.press("Space");
  await expect(enable).toHaveAttribute("aria-checked", checked!);
  await enable.hover();
  await expect(page.getByRole("tooltip")).toHaveText("This node is offline. Enablement is saved on the remote node.");
  await drawer.getByRole("textbox", { name: "Alias" }).fill("Local routing alias");
  await drawer.getByRole("radio", { name: "Prefer" }).click();
  await drawer.getByRole("textbox", { name: /^Reason for the preference of high$/ }).fill("A local note");
  const published = command(page, "user_policy_publish");
  await page.getByRole("button", { name: "Save", exact: true }).click();
  const payload = (await published).request().postDataJSON().params;
  expect(payload.buddySettings).toEqual([{ buddyId: "windows:codex:openai:gpt-5-codex:high", alias: "Local routing alias" }]);
  expect(payload.preferenceChanges).toMatchObject([{ mode: "prefer", note: "A local note" }]);
});

test.describe("configured node scope", () => {
  test.beforeEach(async ({ context }, testInfo) => {
    await context.setExtraHTTPHeaders({ "X-HMB-Preview-Case": `nodes-${testInfo.testId}` });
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
