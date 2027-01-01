import { expect, type Page } from "@playwright/test";
import { expectNoSidewaysScroll, expectTextUncut, open, openNodes, test } from "./preview";

const macroTask = "macro-11111111-1111-4111-8111-111111111111";
const target = `#tasks/${macroTask}/preview-run-a1/2`;
const windows = "00000000-0000-4000-8000-000000000046";
const homeBridge = "00000000-0000-4000-8000-000000000061";
const labBridge = "00000000-0000-4000-8000-000000000062";
const node = (page: Page, id: string) => page.locator(`[data-mesh-target="${id}"]`);
const bridgeHub = (page: Page, id: string) => page.locator(`[data-bridge-id="${id}"]`);
const canonical = (value: unknown): unknown => Array.isArray(value) ? value.map(canonical)
  : value !== null && typeof value === "object"
    ? Object.fromEntries(Object.keys(value as Record<string, unknown>).sort().map(key => [key, canonical((value as Record<string, unknown>)[key])]))
    : value;
const meshLink = (scheme: "hmb-pair" | "hmb-bridge", payload: unknown) =>
  `${scheme}://${Buffer.from(JSON.stringify(canonical(payload))).toString("base64url")}`;
const command = (page: Page, operation: string) => page.waitForResponse(response =>
  new URL(response.url()).pathname === "/api/command" && response.request().postDataJSON().operation === operation);

test.use({ locale: "en-US", colorScheme: "dark", reducedMotion: "reduce" });

test("the local inspector changes and restores its workspace root", async ({ page, context }, testInfo) => {
  const { inspector } = await openNodes(page, context, `root-${testInfo.testId}`, true);
  const change = inspector.getByRole("button", { name: "Change", exact: true });
  await expect(inspector.getByText("/synthetic-preview/state/workspaces", { exact: true })).toBeVisible();
  await change.click();
  const dialog = page.getByRole("dialog", { name: "Workspace root" });
  const path = dialog.getByRole("textbox", { name: "Native absolute path" });
  let commands = 0;
  page.on("request", request => {
    if (new URL(request.url()).pathname === "/api/command" && request.postDataJSON().operation === "node_workspace_root") commands++;
  });
  await path.fill("relative");
  await dialog.getByRole("button", { name: "Save" }).click();
  await expect(dialog.getByRole("alert")).toContainText("native absolute path");
  expect(commands).toBe(0);
  const custom = `/synthetic-preview/模拟 data/${"a".repeat(85)}`;
  const budget = dialog.getByText(/recommended limit is 120/);
  await expect(budget).toHaveCount(0);
  await path.fill("/" + "a".repeat(77));
  await expect(budget).toHaveCount(0);
  await path.fill("/" + "a".repeat(76) + "🧪");
  await expect(budget).toContainText("121 Windows UTF-16 units");
  await path.fill(custom);
  await expect(budget).toBeVisible();
  await expect(dialog.getByText("Spaces or non-ASCII characters", { exact: false })).toBeVisible();
  const writing = command(page, "node_workspace_root");
  await dialog.getByRole("button", { name: "Save" }).click();
  expect((await writing).request().postDataJSON().params).toEqual({ path: custom });
  await expect(dialog).toHaveCount(0);
  await expect(inspector.getByText(custom, { exact: true })).toBeVisible();
  await change.click();
  await expect(dialog.getByText(/recommended limit is 120/)).toBeVisible();
  const restoring = command(page, "node_workspace_root");
  await dialog.getByRole("button", { name: "Restore default" }).click();
  expect((await restoring).request().postDataJSON().params).toEqual({ path: null });
  await expect(dialog).toHaveCount(0);
  await expect(inspector.getByText("/synthetic-preview/state/workspaces", { exact: true })).toBeVisible();
});

test.describe("Chinese workspace root label", () => {
  test.use({ locale: "zh-CN" });

  test("fits on one line in the local inspector", async ({ page, context }, testInfo) => {
    const { inspector } = await openNodes(page, context, "root-label", true);
    const label = inspector.locator("dt").filter({ hasText: /^工作区根目录$/ });
    await expect(label).toBeVisible();
    await page.evaluate(() => document.fonts.ready);
    expect(await label.evaluate(element => {
      const range = document.createRange();
      range.selectNodeContents(element);
      return range.getClientRects().length;
    })).toBe(1);
    await inspector.screenshot({ path: testInfo.outputPath("workspace-root-zh.png") });
  });
});

test("gates Mesh behind Settings on a single-node board and locks it on when Bridges or bound devices exist", async ({ page, context }, testInfo) => {
  await context.setExtraHTTPHeaders({ "X-HMB-Preview-Case": `single-gate-${testInfo.testId}` });
  let liveReads = 0;
  await page.route("**/api/nodes/live", async route => { liveReads++; await route.continue(); });
  await open(page, "#mesh");
  const nav = page.getByRole("navigation").first();
  await expect(nav.getByRole("link")).toHaveCount(3);
  await expect(nav.getByRole("link", { name: "Mesh" })).toHaveCount(0);
  await expect(page.getByRole("heading", { name: "Mesh is off" })).toBeVisible();
  expect(liveReads).toBe(0);

  await page.goto("#settings");
  const meshSection = page.getByRole("region", { name: "Mesh", exact: true });
  const toggle = meshSection.getByRole("switch", { name: "Enable Mesh" });
  await expect(toggle).toHaveAttribute("aria-checked", "false");
  await expect(toggle).not.toHaveAttribute("aria-disabled", "true");
  await expect(meshSection.getByRole("link", { name: "Open Mesh" })).toHaveCount(0);

  await toggle.click();
  await expect(toggle).toHaveAttribute("aria-checked", "true");
  await expect(nav.getByRole("link")).toHaveCount(4);
  await expect(nav.getByRole("link", { name: "Mesh" })).toBeVisible();
  await expect(meshSection.getByRole("link", { name: "Open Mesh" })).toHaveAttribute("href", "#mesh");

  await page.reload();
  await expect(page.getByRole("navigation").first().getByRole("link", { name: "Mesh" })).toBeVisible();
  await page.getByRole("region", { name: "Mesh", exact: true }).getByRole("switch", { name: "Enable Mesh" }).click();
  await expect(page.getByRole("navigation").first().getByRole("link", { name: "Mesh" })).toHaveCount(0);

  // Configured Mesh automatically enables the page and locks the Settings switch until devices and Bridges are removed.
  await context.setExtraHTTPHeaders({ "X-HMB-Preview-Case": `mesh-gate-${testInfo.testId}` });
  await page.reload();
  const lockedSection = page.getByRole("region", { name: "Mesh", exact: true });
  const lockedToggle = lockedSection.getByRole("switch", { name: "Enable Mesh" });
  await expect(page.getByRole("navigation").first().getByRole("link", { name: "Mesh" })).toBeVisible();
  await expect(lockedToggle).toHaveAttribute("aria-checked", "true");
  await expect(lockedToggle).toHaveAttribute("aria-disabled", "true");
  await expect(lockedSection).toContainText("unbind all devices and remove all Bridges");
  await lockedToggle.focus();
  await page.keyboard.press("Space");
  await expect(lockedToggle).toHaveAttribute("aria-checked", "true");
  await lockedToggle.click({ force: true });
  await expect(lockedToggle).toHaveAttribute("aria-checked", "true");
  await lockedSection.getByRole("link", { name: "Open Mesh" }).click();
  await expect(page).toHaveURL(/#mesh$/);
  await expect(page.locator('[data-slot="node-inspector"]')).toBeVisible();
});

test("shows single-node onboarding, focuses the pairing link input, and saves local alias", async ({ page, context }, testInfo) => {
  const { inspector, canvas, stage } = await openNodes(page, context, testInfo.testId, false);
  await expect(stage.locator(".mesh-hud")).toHaveCount(0);
  await expect(stage.locator(".mesh-legend")).toHaveCount(0);
  await expect(stage.locator(".mesh-footer")).toHaveCount(0);
  const local = node(page, "local");
  await expect(local).toBeVisible();
  await expect(canvas.locator("[data-mesh-target][data-mesh-kind=ghost]")).toHaveCount(2);
  await expect(canvas.locator("[data-mesh-pill]")).toHaveCount(0);
  await expect(stage.locator(".mesh-canvas-actions").getByRole("button")).toHaveText(["Configure Bridge", "Join Mesh", "Link device"]);
  await node(page, "join").focus();
  await page.keyboard.press("Space");
  await expect(inspector.getByRole("textbox", { name: "Pairing link" })).toBeFocused();
  await local.press("Enter");
  const alias = inspector.getByRole("textbox", { name: "Alias" });
  const beforeBox = (await alias.boundingBox())!;
  expect(beforeBox.width).toBeLessThanOrEqual(152);
  await alias.fill("Workshop");
  const afterBox = (await alias.boundingBox())!;
  expect(Math.abs(afterBox.width - beforeBox.width)).toBeLessThan(1);
  await inspector.getByRole("button", { name: "Save alias" }).click();
  await expect(local).toHaveAccessibleName("Workshop · Local");
  await page.reload();
  await expect(alias).toHaveValue("Workshop");
  await page.goto(target);
  await expect(page.locator('[data-slot="execution-target"]')).toHaveCount(0);
});

test("adds a Bridge strictly via bridge link and generates a one-step pairing link with Bridge config included", async ({ page, context }, testInfo) => {
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  const { inspector, canvas, stage } = await openNodes(page, context, testInfo.testId, false);
  await stage.getByRole("button", { name: "Configure Bridge" }).click();
  await expect(inspector.getByLabel("Bridge token")).toHaveCount(0);
  const newLink = meshLink("hmb-bridge", { v: 1, bridge: "https://bridge-new.synthetic.invalid", bridgeToken: "synthetic-token" });
  await inspector.getByRole("textbox", { name: "Bridge link" }).fill(newLink);
  const configure = command(page, "mesh_configure");
  await inspector.getByRole("button", { name: "Add Bridge" }).click();
  expect((await configure).request().postDataJSON().params).toEqual({
    action: "add",
    bridgeLink: newLink,
  });
  await expect(canvas.getByRole("button", { name: "Bridge", exact: true })).toBeVisible();
  await expect(inspector.getByRole("textbox", { name: "Bridge link" })).toHaveValue("");
  await stage.getByRole("button", { name: "Link device" }).click();
  const generate = inspector.getByRole("button", { name: "Generate link" });
  await expect(generate).toBeFocused();
  await expect(stage.locator(".mesh-canvas-actions").getByRole("button")).toHaveText(["Add Bridge", "Join Mesh", "Link device"]);
  const direction = inspector.locator('[data-slot="pairing-direction"]');
  await expect(direction).toHaveAttribute("data-direction", "one-way");
  await expect(direction).toContainText("Outbound only");
  const switchDirection = inspector.getByRole("button", { name: "Switch direction" });
  await expect(switchDirection).toHaveAttribute("aria-pressed", "false");
  await switchDirection.click();
  await expect(direction).toHaveAttribute("data-direction", "bidirectional");
  await expect(direction).toContainText("Bidirectional");
  await expect(switchDirection).toHaveAttribute("aria-pressed", "true");
  const generation = command(page, "mesh_invite");
  await generate.click();
  const generated = await generation;
  expect(generated.request().postDataJSON().params).toMatchObject({ direction: "bidirectional", bridgeId: expect.any(String) });
  const pairingInput = inspector.getByRole("textbox", { name: "Pairing link" });
  await expect(pairingInput).toHaveValue(/^hmb-pair:\/\/[\w-]+$/);
  const link = await pairingInput.inputValue();
  await expect.poll(() => page.evaluate(() => navigator.clipboard.readText())).toBe(link);
  const payload = JSON.parse(Buffer.from(link.slice("hmb-pair://".length), "base64url").toString("utf8"));
  expect(payload).toMatchObject({ direction: "bidirectional", mesh: { bridge: "https://bridge-new.synthetic.invalid" } });
  const timer = inspector.getByRole("timer", { name: "Pairing link time remaining" });
  await expect(timer).toHaveText(/^\d{2}:\d{2}$/);
  const initial = await timer.textContent();
  await expect(timer).not.toHaveText(initial!);

  await page.reload();
  await expect(pairingInput).toHaveValue(link);
  const otherPage = await context.newPage();
  await open(otherPage, "#mesh");
  const otherInspector = otherPage.getByRole("complementary", { name: "Node inspector" });
  await expect(otherInspector.getByText(/A pairing link is active/)).toBeVisible();
  await expect(otherInspector.getByRole("textbox", { name: "Pairing link" })).toHaveCount(0);
  await expect(otherInspector.getByRole("timer")).toHaveText(/^\d{2}:\d{2}$/);
  const revoked = command(otherPage, "mesh_invite_revoke");
  await otherInspector.getByRole("button", { name: "Close link" }).click();
  const revoke = await revoked;
  expect(revoke.request().postDataJSON().params).toEqual({ inviteId: payload.inviteId });
  expect(revoke.ok()).toBe(true);
  await expect(otherInspector.getByRole("timer")).toHaveCount(0);
  await otherPage.close();
  await expect(pairingInput).toHaveCount(0);
  await expect.poll(() => page.evaluate(() => Object.keys(sessionStorage).filter(key => key.startsWith("hmb:mesh-links:")))).toEqual([]);
});

for (const [theme, language] of [["dark", "en-US"], ["light", "zh-CN"]] as const) {
  test.describe(`React Flow topology in ${theme} and ${language}`, () => {
    test.use({ colorScheme: theme, locale: language, viewport: { width: 1440, height: 850 } });

    test("renders clear Bridge selection, supports wheel zoom, allows unlimited free dragging, and resets layout", async ({ page, context }, testInfo) => {
      const { canvas, inspector } = await openNodes(page, context, testInfo.testId, true);
      await expect(page.locator("html")).toHaveAttribute("data-theme", theme);
      await expect(inspector).toHaveCSS("border-radius", "0px");
      await expect(canvas.locator("[data-mesh-target]")).toHaveCount(6);
      await expect(canvas.locator("[data-mesh-pill]")).toHaveText(language === "zh-CN" ? ["38.2 ms · 桥接转发", "1.4 ms · P2P"] : ["38.2 ms · Bridge", "1.4 ms · P2P"]);

      // Bridge shows an unmistakable visual change when selected vs unselected.
      const bridgeNode = bridgeHub(page, homeBridge);
      const bridgeFrame = bridgeNode.locator(".mesh-hub-frame");
      const unselectedFill = await bridgeFrame.evaluate(el => getComputedStyle(el).fill);
      const unselectedStroke = await bridgeFrame.evaluate(el => getComputedStyle(el).strokeWidth);
      await bridgeNode.click();
      await expect(bridgeNode).toHaveAttribute("data-selected", "true");
      const selectedFill = await bridgeFrame.evaluate(el => getComputedStyle(el).fill);
      const selectedStroke = await bridgeFrame.evaluate(el => getComputedStyle(el).strokeWidth);
      expect(selectedFill).not.toBe(unselectedFill);
      expect(parseFloat(selectedStroke)).toBeGreaterThan(parseFloat(unselectedStroke));

      // Pure icon-only floating controls (no visible text or HUD clutter), and mouse wheel zooms the React Flow viewport smoothly.
      const zoomGroup = canvas.getByRole("group", { name: language === "zh-CN" ? "画布缩放" : "Canvas zoom controls" });
      await expect(zoomGroup.getByRole("button")).toHaveCount(4);
      await expect(zoomGroup).toHaveText("");
      const viewport = canvas.locator(".react-flow__viewport");
      const scaleOf = () => viewport.evaluate(el => {
        const match = getComputedStyle(el).transform.match(/^matrix\(([^,]+)/);
        return match ? Number(match[1]) : 1;
      });
      const initialScale = await scaleOf();
      const stageBox = (await canvas.boundingBox())!;
      await page.mouse.move(stageBox.x + stageBox.width / 2, stageBox.y + stageBox.height / 2);
      await page.mouse.wheel(0, -320);
      await expect.poll(scaleOf).toBeGreaterThan(initialScale);

      // Dragging an unselected node selects it immediately, moves freely past the old clamp, and preserves selection after release.
      const remote = node(page, `node:${windows}`);
      await expect(remote).toHaveAttribute("data-selected", "false");
      const before = (await remote.boundingBox())!;
      await page.mouse.move(before.x + before.width / 2, before.y + before.height / 2);
      await page.mouse.down();
      await page.mouse.move(before.x + before.width / 2 + 160, before.y + before.height / 2 + 95, { steps: 10 });
      await expect(remote).toHaveAttribute("data-selected", "true");
      await expect(inspector.getByRole("heading", { name: "Windows lab" })).toBeVisible();
      await expect(canvas.locator('[data-link="bridge-standby"][data-highlighted="true"]')).toHaveCount(1);
      await expect(canvas.locator('[data-link="p2p"][data-highlighted="true"]')).toHaveCount(1);
      await page.mouse.up();
      await page.mouse.move(10, 10);
      await expect(canvas.locator('[data-highlighted="true"]')).toHaveCount(0);
      const after = (await remote.boundingBox())!;
      expect(Math.hypot(after.x - before.x, after.y - before.y)).toBeGreaterThan(100);

      // Reset layout restores default placement.
      await page.getByRole("button", { name: language === "zh-CN" ? "重置布局" : "Reset layout" }).click();
      await expect.poll(async () => {
        const restored = (await remote.boundingBox())!;
        return Math.hypot(restored.x - after.x, restored.y - after.y);
      }).toBeGreaterThan(60);

      await expectNoSidewaysScroll(page);
    });
  });
}

test.describe("multi-bridge topology", () => {
  test.use({ locale: "en-US", colorScheme: "dark", viewport: { width: 1440, height: 900 } });

  test("renders symmetric standby affiliation for P2P peers, active amber legs for forwarded peers, and quiet link generation", async ({ page, context }, testInfo) => {
    await context.grantPermissions(["clipboard-read", "clipboard-write"]);
    const { canvas, inspector, stage } = await openNodes(page, context, testInfo.testId, true);
    await expect(canvas.locator("[data-mesh-kind=bridge][data-bridge-id]")).toHaveCount(2);
    await expect(bridgeHub(page, homeBridge)).toHaveAccessibleName("Home Bridge · Bridge");
    await expect(bridgeHub(page, labBridge)).toHaveAccessibleName("Lab Bridge · Bridge");
    // Home Bridge owns P2P peer (Windows lab) -> standby on both Local->Home and Home->Windows, plus active P2P edge.
    // Lab Bridge owns forwarded peer -> active amber on both Local->Lab and Lab->Peer.
    await expect(bridgeHub(page, homeBridge)).toHaveAttribute("data-bridge-activity", "standby");
    await expect(bridgeHub(page, labBridge)).toHaveAttribute("data-bridge-activity", "forwarding");
    await expect(canvas.locator('[data-link="bridge-standby"]')).toHaveCount(2);
    await expect(canvas.locator('[data-link="bridge-active"]')).toHaveCount(1);
    await expect(canvas.locator('[data-link="bridge"]')).toHaveCount(1);
    await expect(canvas.locator('[data-link="p2p"]')).toHaveCount(1);

    // Resting state has zero highlighted edges regardless of selection; hovering any node uniformly emphasizes only its incident edges.
    await expect(canvas.locator('[data-highlighted="true"]')).toHaveCount(0);
    await bridgeHub(page, homeBridge).hover();
    await expect(canvas.locator('[data-link="bridge-standby"][data-highlighted="true"]')).toHaveCount(2);
    const standbyStroke = await canvas.locator('[data-link="bridge-standby"]').first().evaluate(el => getComputedStyle(el).stroke);
    const activeBridgeStroke = await canvas.locator('[data-link="bridge"]').first().evaluate(el => getComputedStyle(el).stroke);
    expect(standbyStroke).not.toBe(activeBridgeStroke);

    await node(page, `node:${windows}`).hover();
    await expect(canvas.locator('[data-link="bridge-standby"][data-highlighted="true"]')).toHaveCount(1);
    await expect(canvas.locator('[data-link="p2p"][data-highlighted="true"]')).toHaveCount(1);

    await node(page, "local").hover();
    await expect(canvas.locator('[data-link="bridge-standby"][data-highlighted="true"]')).toHaveCount(1);
    await expect(canvas.locator('[data-link="p2p"][data-highlighted="true"]')).toHaveCount(1);
    await expect(canvas.locator('[data-link="bridge-active"][data-highlighted="true"]')).toHaveCount(1);

    await page.mouse.move(10, 10);
    await expect(canvas.locator('[data-highlighted="true"]')).toHaveCount(0);

    await bridgeHub(page, homeBridge).click();
    await page.mouse.move(10, 10);
    await expect(canvas.locator('[data-highlighted="true"]')).toHaveCount(0);
    await expect(inspector.getByText("Relay ID")).toHaveCount(0);
    await inspector.getByRole("button", { name: "Technical details" }).click();
    await expect(inspector.getByText("Relay ID")).toBeVisible();

    await node(page, `node:${windows}`).click();
    await page.mouse.move(10, 10);
    await expect(node(page, `node:${windows}`)).toHaveAttribute("data-selected", "true");
    await canvas.locator(".react-flow__pane").click({ position: { x: 24, y: 24 } });
    await expect(node(page, `node:${windows}`)).toHaveAttribute("data-selected", "true");
    await expect(canvas.locator('[data-highlighted="true"]')).toHaveCount(0);

    await bridgeHub(page, labBridge).click();
    await expect(inspector.getByRole("heading", { name: "Lab Bridge" })).toBeVisible();
    await expect(inspector).toContainText("https://bridge-two.synthetic.invalid");
    await stage.getByRole("button", { name: "Link device" }).click();
    const generate = inspector.getByRole("button", { name: "Generate link" });
    await expect(generate).toBeFocused();
    const picker = inspector.locator('[data-slot="pairing-bridge-picker"]');
    await expect(picker).toHaveAttribute("data-selected-bridge-id", labBridge);
    await expect(picker).toContainText("Lab Bridge");
    const generation = command(page, "mesh_invite");
    await generate.click();
    expect((await generation).request().postDataJSON().params).toEqual({ bridgeId: labBridge, direction: "one-way" });
    await expect(inspector.getByRole("textbox", { name: "Pairing link" })).toHaveValue(/^hmb-pair:\/\/[\w-]+$/);

    // Switching bridges via the dropdown list selects Home Bridge and keeps standby calm.
    await picker.click();
    await page.getByRole("option", { name: /Home Bridge/ }).click();
    await expect(picker).toHaveAttribute("data-selected-bridge-id", homeBridge);
    await expect(picker).toContainText("Home Bridge");
    const homeGeneration = command(page, "mesh_invite");
    await generate.click();
    expect((await homeGeneration).request().postDataJSON().params).toEqual({ bridgeId: homeBridge, direction: "one-way" });
    await expect(bridgeHub(page, homeBridge)).toHaveAttribute("data-bridge-activity", "standby");
    await expect(canvas.locator('[data-link="bridge-signaling"]')).toHaveCount(0);
    await inspector.getByRole("button", { name: "Close link" }).click();
    await expect(inspector.getByRole("textbox", { name: "Pairing link" })).toHaveCount(0);

    // Renaming a Bridge keeps a stable compact input width and updates its canvas hub and heading without signaling.
    await bridgeHub(page, labBridge).click();
    const aliasInput = inspector.getByRole("textbox", { name: "Alias" });
    await expect(aliasInput).toHaveValue("Lab Bridge");
    const bridgeAliasBefore = (await aliasInput.boundingBox())!;
    await aliasInput.fill("Singapore Bridge");
    const bridgeAliasAfter = (await aliasInput.boundingBox())!;
    expect(Math.abs(bridgeAliasAfter.width - bridgeAliasBefore.width)).toBeLessThan(1);
    const rename = command(page, "mesh_configure");
    await inspector.getByRole("button", { name: "Save alias" }).click();
    expect((await rename).request().postDataJSON().params).toEqual({ action: "rename", bridgeId: labBridge, label: "Singapore Bridge" });
    await expect(bridgeHub(page, labBridge)).toHaveAccessibleName("Singapore Bridge · Bridge");
    await expect(inspector.getByRole("heading", { name: "Singapore Bridge" })).toBeVisible();
    await aliasInput.fill("");
    const clearAlias = command(page, "mesh_configure");
    await inspector.getByRole("button", { name: "Save alias" }).click();
    expect((await clearAlias).request().postDataJSON().params).toEqual({ action: "rename", bridgeId: labBridge, label: null });
    await expect(bridgeHub(page, labBridge)).toHaveAccessibleName("Bridge");

    // Updating through a Bridge link reaches the selected Bridge.
    const link = meshLink("hmb-bridge", { v: 1, bridge: "https://bridge-two.synthetic.invalid", bridgeToken: "rotated-token", label: "Renamed Lab" });
    const updateForm = inspector.getByRole("textbox", { name: "Bridge link" });
    await updateForm.fill(link);
    const update = command(page, "mesh_configure");
    await inspector.getByRole("button", { name: "Update Bridge" }).click();
    expect((await update).request().postDataJSON().params).toEqual({ action: "update", bridgeId: labBridge, bridgeLink: link });
    await expect(bridgeHub(page, labBridge)).toHaveAccessibleName("Renamed Lab · Bridge");

    // Adding a Bridge from a link adds its own hub, and an unused Bridge can be removed.
    await stage.getByRole("button", { name: "Add Bridge" }).click();
    const tempLink = meshLink("hmb-bridge", { v: 1, bridge: "https://bridge-temp.synthetic.invalid", bridgeToken: "temp-token", label: "Temp Bridge" });
    await inspector.getByRole("textbox", { name: "Bridge link" }).fill(tempLink);
    const add = command(page, "mesh_configure");
    await inspector.getByRole("button", { name: "Add Bridge" }).click();
    expect((await add).request().postDataJSON().params).toEqual({ action: "add", bridgeLink: tempLink });
    await expect(canvas.locator("[data-mesh-kind=bridge][data-bridge-id]")).toHaveCount(3);
    await expect(canvas.getByRole("button", { name: "Temp Bridge · Bridge" })).toBeVisible();
    await canvas.getByRole("button", { name: "Temp Bridge · Bridge" }).click();
    await inspector.locator("header").getByRole("button", { name: "Remove", exact: true }).click();
    const removal = page.getByRole("dialog", { name: "Remove this Bridge?" });
    const remove = command(page, "mesh_configure");
    await removal.getByRole("button", { name: "Remove Bridge" }).click();
    expect((await remove).request().postDataJSON().params).toMatchObject({ action: "remove", bridgeId: expect.any(String) });
    await expect(canvas.locator("[data-mesh-kind=bridge][data-bridge-id]")).toHaveCount(2);
  });
});

test("keeps cards legible on a narrow phone and follows reduced motion", async ({ page, context }, testInfo) => {
  await page.setViewportSize({ width: 390, height: 780 });
  await page.emulateMedia({ reducedMotion: "no-preference" });
  const { canvas, inspector } = await openNodes(page, context, testInfo.testId, true);
  await expect(canvas.locator(".mesh-flow-pulse")).toHaveCount(2);
  await expectTextUncut(page.getByRole("banner").first().locator("a, p"));
  await node(page, `node:${windows}`).focus();
  await page.keyboard.press("Space");
  await expect(inspector.getByRole("heading", { name: "Windows lab" })).toBeVisible();
  await page.getByRole("button", { name: "Fit view" }).click();
  await page.emulateMedia({ reducedMotion: "reduce" });
  await expect(canvas.locator(".mesh-flow-pulse")).toHaveCount(0);
  await expectNoSidewaysScroll(page);
});

test("tabs active inbound and inbound peers, revokes inbound with immediate stop, and opens the local node’s Models", async ({ page, context }, testInfo) => {
  const { inspector } = await openNodes(page, context, testInfo.testId, true);
  await expect(inspector.locator("h3")).toHaveText([
    "Node details",
    "Link device",
  ]);
  await expect(inspector.getByRole("checkbox")).toHaveCount(0);
  const activeTab = inspector.getByRole("tab", { name: "Active inbound 1" });
  const peersTab = inspector.getByRole("tab", { name: "Inbound peers 1" });
  await expect(activeTab).toHaveAttribute("aria-selected", "true");
  await expect(activeTab).toHaveCSS("font-size", "14px");
  await expect(activeTab).toHaveCSS("font-weight", "500");

  await peersTab.click();
  await inspector.getByRole("button", { name: "Revoke inbound", exact: true }).click();
  const confirmation = page.getByRole("dialog", { name: "Revoke this device’s inbound access?" });
  await expect(confirmation).toContainText("immediately stops");
  await expect(confirmation).toContainText("can still dispatch to the peer");
  const revoked = command(page, "inbound_revoke");
  await confirmation.getByRole("button", { name: "Revoke inbound", exact: true }).click();
  expect((await revoked).ok()).toBe(true);
  await expect(inspector.getByText("Stopping inbound work · 1 active")).toBeVisible();

  await activeTab.click();
  await expect(inspector.getByText("Stop requested", { exact: true })).toBeVisible();

  await inspector.getByRole("link", { name: /Manage this node’s buddies/ }).click();
  await expect(page).toHaveURL(/#buddies\/models\/node\/[0-9a-f-]+$/);
  await expect(page.getByRole("button", { name: "Execution node scope: local" })).toBeVisible();
  await expect(page.getByRole("button", { name: "local / codex / openai / gpt-5-codex", exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Windows lab / codex / openai / gpt-5-codex", exact: true })).toHaveCount(0);
});

test("previews and joins a bidirectional pairing link in one step", async ({ page, context }, testInfo) => {
  const { inspector, canvas } = await openNodes(page, context, testInfo.testId, true);
  const pairingPayload = {
    v: 1,
    nodeId: "00000000-0000-4000-8000-000000000053",
    boardId: "00000000-0000-4000-8000-000000000057",
    nodeName: "Dev VM",
    pairRoute: "hmb-pair-00000000-0000-4000-8000-000000000053",
    seedUrl: "iroh://" + "5".repeat(64),
    inviteId: "00000000-0000-4000-8000-000000000061",
    inviteSecret: "e".repeat(64),
    direction: "bidirectional",
    mesh: {
      v: 1,
      bridge: "https://bridge.synthetic.invalid",
      bridgeToken: "synthetic-preview-token",
      clusterSecret: "f".repeat(64),
      seeds: ["iroh://" + "5".repeat(64)],
    },
  };
  const link = meshLink("hmb-pair", pairingPayload);
  await page.getByRole("button", { name: "Join Mesh" }).click();
  await inspector.getByRole("textbox", { name: "Pairing link" }).fill(link);
  const preview = inspector.getByLabel("Pairing link preview");
  await expect(preview.getByText("Dev VM", { exact: true })).toBeVisible();
  await expect(inspector.getByText("Bidirectional (dispatch both ways)")).toBeVisible();
  await expect(inspector.getByRole("radio")).toHaveCount(0);
  const paired = command(page, "mesh_pair");
  await inspector.getByRole("button", { name: "Join & connect" }).click();
  expect((await paired).request().postDataJSON().params).toEqual({ target: link });
  await expect(canvas.getByRole("button", { name: "Dev VM · Remote" })).toBeVisible();
});

test("reflects live access revocation on the remote card and inspector", async ({ page, context }, testInfo) => {
  let authRevoked = true;
  await page.route("**/api/nodes/live", async route => {
    const response = await route.fetch();
    await route.fulfill({ response, json: { ...await response.json(), authRevokedNodeIds: authRevoked ? [windows] : [] } });
  });
  const { inspector } = await openNodes(page, context, testInfo.testId, true);
  const remote = node(page, `node:${windows}`);
  await expect(remote).toHaveAccessibleName("Windows lab · Peer revoked access");
  await expect(remote.getByText("Peer revoked access")).toBeVisible();
  await expectTextUncut(remote.getByText("Peer revoked access"));
  await remote.press("Enter");
  const pill = inspector.locator(".node-status-pill");
  await expect(pill).toHaveText("Peer revoked access");
  await expect(pill).toHaveAttribute("data-mesh-kind", "auth-revoked");
  const warningTone = await pill.evaluate(el => {
    const style = getComputedStyle(el);
    return style.getPropertyValue("--mesh-tone").trim() === style.getPropertyValue("--fail").trim();
  });
  expect(warningTone).toBe(true);
  await expect(inspector.getByText(/Select Unbind above first/)).toBeVisible();
  await expect(inspector.getByText("Outbound revoked · inbound active", { exact: true })).toBeVisible();
  await inspector.locator("header").getByRole("button", { name: "Unbind" }).click();
  const confirmation = page.getByRole("dialog", { name: "Unbind this node?" });
  await expect(confirmation).toContainText("disconnects both outbound and inbound access");
  await expect(confirmation).toContainText("immediately stops");
  await confirmation.getByRole("button", { name: "Cancel" }).click();
  authRevoked = false;
  await expect(remote).toHaveAttribute("data-mesh-kind", "p2p");
  await expect(pill).toContainText("Direct P2P");
  await expect(inspector.getByText(/Your local alias and history are kept/)).toHaveCount(0);
});

test("previews exact cross-node services, splits on confirmation, places alias and revoke cleanly, and opens that node’s Models", async ({ page, context }, testInfo) => {
  const { inspector } = await openNodes(page, context, testInfo.testId, true);
  await node(page, `node:${windows}`).press("Enter");
  await expect(inspector.locator("h3")).toHaveText(["Node details", "Default concurrency"]);
  await expect(inspector.locator("dt").nth(0)).toHaveText("Name");
  await expect(inspector.locator("dt").nth(1)).toHaveText("Alias");
  await expect(inspector.locator("dt").nth(2)).toHaveText("ID");
  await expect(inspector.locator("dt").nth(3)).toHaveText("Platform");
  await expect(inspector.locator("header")).toContainText("Direct P2P");
  await expect(inspector.locator("header").getByRole("button", { name: "Unbind" })).toBeVisible();
  await expect(inspector.locator('[data-slot="node-metrics"]')).toContainText("1.4 ms");
  const shareBox = inspector.getByRole("checkbox", { name: "Join shared concurrency groups by default" });
  await expect(shareBox).toBeChecked();
  const preview = command(page, "node_account_scope");
  await shareBox.click();
  expect((await preview).request().postDataJSON().params).toEqual({ nodeId: windows, accountScope: "separate", preview: true });
  const dialog = page.getByRole("dialog", { name: "Stop joining shared concurrency groups" });
  const services = dialog.getByRole("list", { name: "Affected model services" });
  await expect(services.getByRole("listitem")).toHaveCount(1);
  await expect(services).toContainText("gpt-5-codex");
  await expect(services).toContainText("codex / openai");
  await expect(services).toContainText("Codex subscription");
  await expect(dialog.getByRole("button", { name: "Keep existing groups" })).toBeEnabled();
  const applied = command(page, "node_account_scope");
  await dialog.getByRole("button", { name: "Split listed services" }).click();
  expect((await applied).request().postDataJSON().params).toEqual({ nodeId: windows, accountScope: "separate", splitExisting: true });
  await expect(shareBox).not.toBeChecked();
  await inspector.getByRole("link", { name: /Manage this node’s buddies/ }).click();
  await expect(page).toHaveURL(new RegExp(`#buddies/models/node/${windows}$`));
  await expect(page.getByRole("button", { name: "Execution node scope: Windows lab" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Windows lab / codex / openai / gpt-5-codex", exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "local / codex / openai / gpt-5-codex", exact: true })).toHaveCount(0);
});

test("locks only enablement when a paired node goes offline", async ({ page, context }, testInfo) => {
  await page.route("**/api/nodes/live", async route => {
    const response = await route.fetch();
    const body = await response.json();
    const peer = body.bridges.flatMap((bridge: { peers: { nodeId: string }[] }) => bridge.peers)
      .find((row: { nodeId: string }) => row.nodeId === windows);
    Object.assign(peer, { status: "Dead", selectedPath: null });
    await route.fulfill({ response, json: body });
  });
  const { inspector } = await openNodes(page, context, testInfo.testId, true);
  await node(page, `node:${windows}`).press("Enter");
  await expect(inspector.locator("header")).toContainText("Offline");
  await inspector.getByRole("link", { name: /Manage this node’s buddies/ }).click();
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
    const localRow = model("local").locator("..");
    await expect(localRow.locator("[data-slot=model-concurrency]")).not.toContainText("Codex subscription");
    await models.getByRole("button", { name: "Execution node scope: local" }).click();
    await page.getByRole("option", { name: /Windows lab/ }).click();
    await expect(model("local")).toHaveCount(0);
    await expect(model("Windows lab")).toBeVisible();
    await model("Windows lab").click();
    await expect(models.getByRole("region", { name: "Windows lab / codex / openai / gpt-5-codex", exact: true })
      .locator("[data-slot=model-concurrency-trigger]")).toContainText("Codex subscription");

    await page.goto("#buddies/harness");
    const harnesses = page.getByRole("region", { name: "Harnesses", exact: true });
    await expect(harnesses.locator("[data-slot=harness-path]")).toHaveCount(0);
    await expect(harnesses.getByRole("button", { name: "Set path" })).toHaveCount(0);
    await expect(harnesses.locator("[data-slot=harness-source]").first()).toBeVisible();
    const checked = page.waitForResponse(response => response.url().endsWith("/api/command")
      && response.request().postDataJSON().operation === "capabilities");
    await harnesses.getByRole("button", { name: "Check all" }).click();
    expect((await checked).request().postDataJSON().params).toEqual({ refresh: true, nodeId: "00000000-0000-4000-8000-000000000046" });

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
