import { expect, type Locator, type Page } from "@playwright/test";
import type { GroupMember, Snapshot } from "../src/types";
import { contrastOf, expectNoSidewaysScroll, expectTextUncut, open, test } from "./preview";

async function expectSegmentedItemsFlush(scope: Locator) {
  const groups = await scope.locator("[data-slot=segmented]").all();
  expect(groups.length).toBeGreaterThan(0);
  for (const group of groups) {
    if (!(await group.isVisible())) continue;
    const metrics = await group.evaluate(root => {
      const style = getComputedStyle(root);
      const rootRect = root.getBoundingClientRect();
      const topBorder = parseFloat(style.borderTopWidth) || 0;
      const bottomBorder = parseFloat(style.borderBottomWidth) || 0;
      const innerTop = rootRect.top + topBorder;
      const innerHeight = rootRect.height - topBorder - bottomBorder;
      const items = [...root.querySelectorAll<HTMLElement>("[data-slot=segmented-item]")].map(item => {
        const rect = item.getBoundingClientRect();
        return { text: item.textContent?.trim() ?? "", top: rect.top, height: rect.height };
      });
      return { innerTop, innerHeight, items };
    });
    expect(metrics.items.length).toBeGreaterThan(0);
    for (const item of metrics.items) {
      expect(Math.abs(item.height - metrics.innerHeight), `segmented item "${item.text}" height mismatch (${item.height} vs ${metrics.innerHeight})`).toBeLessThanOrEqual(1);
      expect(Math.abs(item.top - metrics.innerTop), `segmented item "${item.text}" top mismatch (${item.top} vs ${metrics.innerTop})`).toBeLessThanOrEqual(1);
    }
  }
}

const toolbar = "[data-slot=limits-toolbar]";
const cSidebar = "[data-slot=concurrency-sidebar]";
const cPanel = "[data-slot=concurrency-group]";
const cMember = "[data-slot=concurrency-member]";
const cNavGroup = "[data-slot=concurrency-group-nav]";
const kSidebar = "[data-slot=cooling-sidebar]";
const kPanel = "[data-slot=cooling-group]";
const kMember = "[data-slot=cooling-member]";
const windows = "00000000-0000-4000-8000-000000000046";

test.beforeEach(async ({ context }, testInfo) => {
  await context.setExtraHTTPHeaders({ "X-HMB-Preview-Case": `nodes-${testInfo.testId}` });
});

test.describe("concurrency and cooling writes", () => {
  test.use({ locale: "en-US", colorScheme: "dark", reducedMotion: "reduce", viewport: { width: 1280, height: 950 } });

  test("manages concurrency groups by drag, keyboard, split, and multi-dimensional picker", async ({ page }) => {
    await open(page, "#buddies/limits");
    await page.locator(cSidebar).getByRole("button", { name: /Codex subscription/ }).click();
    const shared = page.getByRole("region", { name: "Codex subscription", exact: true });
    await page.locator(cSidebar).getByRole("checkbox", { name: /Show single-model defaults/ }).check();
    const destinationNav = page.locator(cSidebar).getByRole("button", { name: /DeepSeek Flash/ });
    const service = `${cMember}[data-member-node="${windows}"]`;
    await expect(shared.locator(cMember)).toHaveCount(2);
    await expect(shared.getByRole("meter")).toHaveAttribute("aria-valuetext", "2 of 2 in use");
    await expect(shared.getByRole("button", { name: "Delete group" })).toHaveAttribute("aria-disabled", "true");

    // Drag a member from the detail pane onto a sidebar target.
    await shared.locator(service).dragTo(destinationNav);
    await expect(shared.locator(cMember)).toHaveCount(1);
    await destinationNav.click();
    const destination = page.getByRole("region", { name: "DeepSeek Flash", exact: true });
    await expect(destination.locator(service)).toHaveCount(1);

    // Move back via keyboard Move dialog.
    const move = destination.locator(service).getByRole("button", { name: "Move" });
    await move.focus();
    await page.keyboard.press("Enter");
    const dialog = page.getByRole("dialog", { name: "Move model service" });
    const search = dialog.getByRole("searchbox", { name: "Search target concurrency groups" });
    if (await search.count()) {
      await expect(search).toBeFocused();
      await search.fill("Codex subscription");
    }
    const choose = dialog.getByRole("button", { name: /Codex subscription/ });
    await choose.focus();
    await page.keyboard.press("Enter");
    await expect(dialog).toHaveCount(0);
    await page.locator(cSidebar).getByRole("button", { name: /Codex subscription/ }).click();
    await expect(shared.locator(service)).toHaveCount(1);

    // Drag to split drop zone creates and assigns atomically.
    const dataTransfer = await page.evaluateHandle(() => new DataTransfer());
    await shared.locator(service).dispatchEvent("dragstart", { dataTransfer });
    const split = page.getByText("Drop here to split into a new concurrency group", { exact: true });
    await split.dispatchEvent("dragover", { dataTransfer });
    await expect(split).toHaveAttribute("data-drop-active", "true");
    await split.dispatchEvent("drop", { dataTransfer });
    const newGroup = page.getByRole("region", { name: "gpt-5-codex · Windows lab", exact: true });
    await expect(newGroup.locator(service)).toHaveCount(1);

    // Merge back via multi-dimensional Add services dialog.
    await page.locator(cSidebar).getByRole("button", { name: /Codex subscription/ }).click();
    await shared.getByRole("button", { name: "Add services" }).click();
    const addDialog = page.getByRole("dialog", { name: /Add model services/ });
    await expectSegmentedItemsFlush(addDialog);
    await addDialog.getByRole("button", { name: "Windows lab" }).click();
    await addDialog.getByRole("button", { name: /Select filtered/ }).click();
    await addDialog.getByRole("button", { name: "Move into group (1)" }).click();
    await expect(shared.locator(service)).toHaveCount(1);
  });

  test("hides zero-enabled groups until Show disabled is checked and reveals untouched single defaults via search, toggle, and deep link", async ({ page }) => {
    await open(page, "#buddies/limits/concurrency");
    const sidebar = page.locator(cSidebar);
    const showDisabled = sidebar.getByRole("checkbox", { name: "Show disabled" });
    const toggle = sidebar.getByRole("checkbox", { name: /Show single-model defaults/ });
    const search = sidebar.getByRole("searchbox");
    const flash = sidebar.getByRole("button", { name: /DeepSeek Flash/ });
    const disabledPro = sidebar.getByRole("button", { name: /deepseek-v4-pro/ });

    // Zero-enabled concurrency groups (even with a custom limit) stay hidden while Show disabled is unchecked.
    await expect(showDisabled).not.toBeChecked();
    await expect(disabledPro).toHaveCount(0);
    await showDisabled.check();
    await expect(disabledPro).toBeVisible();
    await showDisabled.uncheck();
    await expect(disabledPro).toHaveCount(0);

    await expect(toggle).not.toBeChecked();
    await expect(flash).toHaveCount(0);
    await search.fill("deepseek flash");
    await expect(flash).toBeVisible();
    const group = await flash.getAttribute("data-group-id");
    await search.clear();
    await expect(flash).toHaveCount(0);
    await toggle.check();
    await expect(flash).toBeVisible();
    await toggle.uncheck();
    await page.goto(`#buddies/limits/concurrency/${group}`);
    await expect(flash).toHaveAttribute("aria-current", "true");
    await expect(page.getByRole("region", { name: "DeepSeek Flash", exact: true })).toBeFocused();
    await expect(toggle).not.toBeChecked();
  });

  test("creates, edits, deletes concurrency groups and manages cooling groups end-to-end", async ({ page }) => {
    await open(page, "#buddies/limits");
    await page.getByRole("button", { name: "New concurrency group" }).click();
    const create = page.getByRole("dialog", { name: "New concurrency group" });
    await create.getByLabel("Group name").fill("Lab account");
    await create.getByRole("spinbutton", { name: "Concurrency limit" }).fill("0");
    await create.getByRole("button", { name: "Create group" }).click();
    await expect(create.getByRole("alert")).toHaveText("Enter a positive whole number.");
    await create.getByRole("spinbutton", { name: "Concurrency limit" }).fill("4");
    await expect(create.getByText(/terms and rate limits/)).toBeVisible();
    await create.getByRole("button", { name: "Create group" }).click();

    const group = page.getByRole("region", { name: "Lab account", exact: true });
    await expect(group.getByRole("meter")).toHaveAttribute("aria-valuetext", "0 of 4 in use");
    const updates: Record<string, unknown>[] = [];
    page.on("request", request => {
      if (!request.url().endsWith("/api/command") || request.method() !== "POST") return;
      const body = request.postDataJSON();
      if (body.operation === "concurrency_group_update") updates.push(body.params);
    });
    const name = group.getByRole("textbox", { name: "Group name" });
    const actions = group.locator("[data-slot=inline-group-name] [data-slot=inline-actions]");
    const before = await actions.boundingBox();
    await name.fill("");
    await expect(group.getByRole("alert")).toHaveText("Enter a group name.");
    await name.press("Escape");
    await expect(name).toHaveValue("Lab account");
    await name.fill("Lab license");
    expect(await actions.boundingBox()).toEqual(before);
    const nameBox = (await name.boundingBox())!;
    const saveNameBox = (await actions.getByRole("button", { name: "Save" }).boundingBox())!;
    expect(saveNameBox.x - (nameBox.x + nameBox.width)).toBeCloseTo(8, 0);
    await name.press("Enter");
    const edited = page.getByRole("region", { name: "Lab license", exact: true });
    await expect(edited.getByRole("heading", { name: "Lab license" })).toBeVisible();
    await expect(edited.getByRole("meter")).toHaveAttribute("aria-valuetext", "0 of 4 in use");

    const limitEditor = edited.locator("[data-slot=inline-group-limit]");
    const limit = limitEditor.getByRole("spinbutton", { name: "Concurrency limit" });
    const stepper = limitEditor.locator("[data-slot=concurrency-stepper]");
    const limitLabel = limitEditor.getByText("Concurrency limit", { exact: true });
    const occupancyLabel = edited.getByText("In use", { exact: true });
    const [occupancyBox, meterBox, limitLabelBox] = await Promise.all([
      occupancyLabel.boundingBox(), edited.getByRole("meter").boundingBox(), limitLabel.boundingBox(),
    ]);
    expect(meterBox!.x - (occupancyBox!.x + occupancyBox!.width)).toBeCloseTo(8, 0);
    expect(limitLabelBox!.x - (meterBox!.x + meterBox!.width)).toBeLessThanOrEqual(26);
    expect(Math.abs(limitLabelBox!.y - occupancyBox!.y)).toBeLessThanOrEqual(1);
    await expect(stepper).toHaveCSS("border-top-width", "1px");
    await expect(limit).toHaveCSS("border-left-width", "1px");
    await expect(limit).toHaveCSS("border-right-width", "1px");
    const [minus, value, plus] = await stepper.locator(":scope > *").evaluateAll(nodes => nodes.map(node => {
      const { left, right, height, top } = node.getBoundingClientRect();
      return { left, right, height, top };
    }));
    expect([minus.height, value.height, plus.height]).toEqual([28, 28, 28]);
    expect([minus.top, plus.top]).toEqual([value.top, value.top]);
    expect([minus.right, value.right]).toEqual([value.left, plus.left]);
    const stepperBefore = await stepper.boundingBox();
    await limit.fill("1.5");
    await expect(limitEditor.getByRole("alert")).toHaveText("Enter a positive whole number.");
    await limit.press("Escape");
    await limitEditor.getByRole("button", { name: "Increase concurrency limit" }).click();
    await expect(limit).toHaveValue("5");
    expect(await stepper.boundingBox()).toEqual(stepperBefore);
    await expect(limitEditor.getByText(/terms and rate limits/)).toBeVisible();
    await expect(edited.getByRole("meter")).toHaveAttribute("aria-valuemax", "4");
    await limitEditor.getByRole("button", { name: "Save" }).click();
    await expect(edited.getByRole("meter")).toHaveAttribute("aria-valuetext", "0 of 5 in use");
    await expect(page.getByRole("dialog")).toHaveCount(0);
    expect(updates).toHaveLength(2);
    expect(updates[0]).toMatchObject({ name: "Lab license" });
    expect(updates[0]).not.toHaveProperty("concurrencyLimit");
    expect(updates[1]).toMatchObject({ concurrencyLimit: 5 });
    expect(updates[1]).not.toHaveProperty("name");
    await edited.getByRole("button", { name: "Delete group" }).click();
    await expect(page.locator(cSidebar).getByRole("button", { name: /Lab license/ })).toHaveCount(0);

    // Switch to Cooling groups tab: verify active cooling strip, clear cooling, create & dissolve a group.
    await page.locator(toolbar).getByRole("radio", { name: /Cooling groups/ }).click();
    await expect(page.locator("[data-slot=active-cooling-strip]")).toBeVisible();
    const pool = page.getByRole("region", { name: "DeepSeek Official Pool", exact: true });
    await expect(pool.locator("time")).toContainText("Cooling until");
    await pool.getByRole("button", { name: "Clear cooling" }).click();
    await expect(pool.locator("time")).toHaveCount(0);
    await expect(page.locator(toolbar)).toContainText("Cooling 0");

    await page.getByRole("button", { name: "New cooling group" }).click();
    const createCooling = page.getByRole("dialog", { name: "New cooling group" });
    await createCooling.getByLabel("Cooling group name").fill("Codex Bucket");
    await createCooling.getByRole("button", { name: "Codex" }).click();
    await createCooling.getByRole("button", { name: /Select filtered/ }).click();
    await createCooling.getByRole("button", { name: /Create cooling group \(/ }).click();
    const createdPool = page.getByRole("region", { name: "Codex Bucket", exact: true });
    await expect(createdPool).toBeVisible();
    expect(await createdPool.locator(kMember).count()).toBeGreaterThan(0);

    const coolingName = createdPool.getByRole("textbox", { name: "Cooling group name" });
    await coolingName.fill("Team quota");
    await coolingName.press("Enter");
    const renamedPool = page.getByRole("region", { name: "Team quota", exact: true });
    await expect(renamedPool).toBeVisible();
    await expect(page.getByRole("dialog")).toHaveCount(0);
    await renamedPool.getByRole("button", { name: "Dissolve group" }).click();
    const dissolve = page.getByRole("dialog", { name: /Dissolve cooling group/ });
    await dissolve.getByRole("button", { name: "Dissolve" }).click();
    await expect(page.locator(kSidebar).getByRole("button", { name: /Team quota/ })).toHaveCount(0);
  });

  test("switches concurrency and cooling groups in place from Models drawer", async ({ page }) => {
    await open(page, "#buddies/models");
    await page.getByRole("button", { name: "local / codex / openai / gpt-5-codex", exact: true }).click();
    const drawer = page.locator("[data-slot=model-drawer]");
    await expect(drawer.locator("[data-slot=model-concurrency-trigger]")).toContainText("Codex subscription");
    await expect(drawer.locator("[data-slot=model-cooling-trigger]")).toContainText("Standalone");

    const limit = drawer.getByRole("spinbutton", { name: "Concurrency limit" });
    await limit.fill("7");
    await drawer.getByRole("button", { name: "Save limit" }).click();
    await expect(drawer.getByRole("meter")).toHaveAttribute("aria-valuemax", "7");
    await expect(page).toHaveURL(/#buddies\/models\//);

    // Assign to existing cooling group directly from Models drawer.
    await drawer.locator("[data-slot=model-cooling-trigger]").click();
    await page.getByRole("button", { name: /DeepSeek Official Pool/ }).click();
    await expect(drawer.locator("[data-slot=model-cooling-trigger]")).toContainText("DeepSeek Official Pool");

    // Return to standalone cooling.
    await drawer.locator("[data-slot=model-cooling-trigger]").click();
    await page.getByRole("button", { name: /Standalone/ }).click();
    await expect(drawer.locator("[data-slot=model-cooling-trigger]")).toContainText("Standalone");
  });
});

for (const theme of ["dark", "light"] as const) for (const width of [390, 1280]) {
  test.describe(`concurrency and cooling layout in ${theme} at ${width}px`, () => {
    test.use({ locale: "en-US", colorScheme: theme, viewport: { width, height: 900 }, reducedMotion: "reduce" });
    test("keeps flat master-detail rows, visible occupancy, zero header scrollbars and legible controls", async ({ page }) => {
      await page.addInitScript(value => localStorage.setItem("hey-my-buddy.console.theme", value), theme);
      await open(page, "#buddies/limits");
      const headerNav = page.locator('[data-slot="buddy-header"] nav');
      const overflow = await headerNav.evaluate(nav => ({
        scrollHeight: nav.scrollHeight, clientHeight: nav.clientHeight,
        scrollWidth: nav.scrollWidth, clientWidth: nav.clientWidth,
      }));
      expect(overflow.scrollHeight).toBeLessThanOrEqual(overflow.clientHeight);
      if (width >= 1280) expect(overflow.scrollWidth).toBeLessThanOrEqual(overflow.clientWidth);

      await page.locator(cSidebar).getByRole("button", { name: /Codex subscription/ }).click();
      await expect(page.locator(cPanel)).toBeVisible();
      await expect(page.locator("select")).toHaveCount(0);
      await expect(page.locator(`${cPanel} ${cPanel}`)).toHaveCount(0);
      for (const row of await page.locator(`${cPanel} ${cMember}, ${cNavGroup}`).all()) {
        await expect(row).toHaveCSS("border-radius", "0px");
      }
      await expectTextUncut(page.locator(`${cPanel} h2, ${cPanel} [data-slot=limit-node-badge]`));
      await expectSegmentedItemsFlush(page.locator("main"));
      const helpTrigger = page.locator("[data-slot=limits-help]");
      await helpTrigger.click();
      const helpPopover = page.getByRole("dialog", { name: "About concurrency and cooling groups" });
      await expect(helpPopover).toBeVisible();
      const helpBox = await helpPopover.boundingBox();
      expect(helpBox).not.toBeNull();
      expect(helpBox!.x).toBeGreaterThanOrEqual(0);
      expect(helpBox!.x + helpBox!.width).toBeLessThanOrEqual(width + 1);
      await page.keyboard.press("Escape");
      await expect(helpPopover).toHaveCount(0);

      const shared = page.getByRole("region", { name: "Codex subscription", exact: true });
      expect(await contrastOf(shared.getByRole("heading", { level: 2 }))).toBeGreaterThan(4.5);
      const meter = shared.getByRole("meter");
      const slots = meter.locator("[data-slot=concurrency-slot]");
      expect(await slots.count()).toBe(Number(await meter.getAttribute("aria-valuemax")));
      const fill = await slots.locator('xpath=./self::*[@data-state="active" or @data-state="full"]').first().evaluate(element => getComputedStyle(element).backgroundColor);
      const channels = fill.match(/\d+(?:\.\d+)?/g)?.map(Number) ?? [];
      expect(new Set(channels.slice(0, 3)).size).toBeGreaterThan(1);
      await expectNoSidewaysScroll(page);

      // Switch to Cooling groups tab and check layout & contrast too.
      await page.locator(toolbar).getByRole("radio", { name: /Cooling groups/ }).click();
      await expect(page.locator(kPanel)).toBeVisible();
      await expectSegmentedItemsFlush(page.locator("main"));
      await expect(page.locator("select")).toHaveCount(0);
      await expectNoSidewaysScroll(page);
    });
  });
}

const longGroup = "Distributed concurrency pool with a name long enough to scroll in its sidebar";
const longModel = "model-service-with-a-long-model-name-and-several-backend-variants";
const longAlias = "Shared execution node with a long alias used across pools";

async function layoutGroups(page: Page) {
  await page.route("**/api/console", async route => {
    const response = await route.fetch();
    const data: Snapshot = await response.json();
    const local = data.executionNodes.find(node => node.isLocal)!;
    const remote = data.executionNodes.find(node => node.nodeId === windows)!;
    remote.alias = longAlias;
    remote.userAlias = longAlias;
    remote.nodeName = "windows-node-with-a-long-original-name-for-testing";
    const members: GroupMember[] = ["codex", "claude", "dsh", "zcode", "antigravity", "codex", "codex"].map((harness, index) => ({
      harness, provider: "provider", model: index === 0 ? longModel : `model-${index}`,
      nodeId: index === 0 ? remote.nodeId : local.nodeId, nodeAlias: index === 0 ? remote.alias : local.alias,
      enabledEffortCount: 1,
    }));
    data.concurrencyGroups.push(
      { groupId: "layout-wide", name: longGroup, active: 1, limit: 12, effectiveLimit: 12, members },
      { groupId: "layout-large", name: "High capacity", active: 1, limit: 13, effectiveLimit: 13, members: [] },
      { groupId: "layout-idle", name: "Idle capacity", active: 0, limit: 20, effectiveLimit: 20, members: [] },
    );
    data.coolingGroups.push(
      { groupId: "layout-cooling", name: longGroup, coolingUntil: null, consecutiveRejections: 0, members },
      { groupId: "layout-cooling-empty", name: "Empty quota pool", coolingUntil: null, consecutiveRejections: 0, members: [] },
    );
    await route.fulfill({ response, json: data });
  });
}

async function aligned(items: Locator, edge: "left" | "right") {
  const edges = await items.evaluateAll((nodes, axis) => nodes.map(node => node.getBoundingClientRect()[axis]), edge);
  expect(edges.length).toBeGreaterThan(1);
  expect(Math.max(...edges) - Math.min(...edges)).toBeLessThanOrEqual(1);
}

async function expectUnclippedMemberRows(rows: Locator) {
  const clipped = await rows.evaluateAll(items => items.flatMap(row => {
    const { top, bottom } = row.getBoundingClientRect();
    const style = getComputedStyle(row);
    const innerTop = top + parseFloat(style.paddingTop);
    const innerBottom = bottom - parseFloat(style.paddingBottom) - parseFloat(style.borderBottomWidth);
    return [...row.querySelectorAll("[data-slot=scrolling-title], [data-slot=limit-member-state]")].flatMap(cell => {
      const bounds = cell.getBoundingClientRect();
      return bounds.top < innerTop - 1 || bounds.bottom > innerBottom + 1 ? [cell.textContent] : [];
    });
  }));
  expect(clipped).toEqual([]);
}

for (const width of [1440, 390]) test.describe(`limits fixed columns at ${width}px`, () => {
  test.use({ locale: "en-US", colorScheme: "dark", viewport: { width, height: 1000 } });
  test("aligns scope and occupancy independently and keeps member state aligned when names overflow", async ({ page }) => {
    await layoutGroups(page);
    await open(page, "#buddies/limits/concurrency/layout-wide");
    const nav = page.locator(cSidebar);
    const detail = page.getByRole("region", { name: longGroup, exact: true });
    const sidebarRows = nav.locator(cNavGroup);
    await aligned(sidebarRows.locator("[data-slot=harness-slot]"), "left");
    await aligned(sidebarRows.locator("[data-slot=scrolling-title]").filter({ hasNot: page.locator("time") }), "left");
    await aligned(sidebarRows.locator("[data-slot=concurrency-scope]"), "right");
    await aligned(sidebarRows.locator("[data-slot=concurrency-count]"), "right");
    const gaps = await sidebarRows.evaluateAll(rows => rows.map(row => {
      const scope = row.querySelector("[data-slot=concurrency-scope]")!.getBoundingClientRect();
      const dot = row.querySelector("[data-slot=concurrency-status-dot]")!.getBoundingClientRect();
      const count = row.querySelector("[data-slot=concurrency-count]")!.getBoundingClientRect();
      return { dotToCount: count.left - dot.right, scopeToDot: dot.left - scope.right };
    }));
    for (const gap of gaps) {
      expect(gap.dotToCount).toBeCloseTo(6, 0);
      expect(gap.scopeToDot).toBeGreaterThan(gap.dotToCount);
    }
    await expect(sidebarRows.locator("[data-slot=concurrency-slot]")).toHaveCount(0);
    const wide = nav.locator('[data-group-id="layout-wide"]');
    const scopes = wide.locator("[data-slot=concurrency-scope]");
    await expect(scopes).toHaveText("2 nodes · 7");
    const liveColor = await wide.getByRole("meter").evaluate(meter => getComputedStyle(meter).color);
    await expect(scopes).toHaveCSS("color", liveColor);
    const idle = nav.locator('[data-group-id="layout-idle"]');
    await expect(idle.locator("[data-slot=concurrency-scope]")).toHaveCSS(
      "color", await idle.getByRole("meter").evaluate(meter => getComputedStyle(meter).color),
    );
    const title = wide.getByText(longGroup, { exact: true });
    expect(await title.locator("..").getAttribute("data-overflow")).toBe("true");
    const slot = wide.locator("[data-slot=harness-slot]");
    const badge = slot.locator("[data-slot=harness-slot-count]");
    const slotBox = (await slot.boundingBox())!;
    const badgeBox = (await badge.boundingBox())!;
    const titleBox = (await title.locator("..").boundingBox())!;
    expect(slotBox.width).toBe(36);
    expect(badgeBox.x + badgeBox.width).toBeLessThan(slotBox.x + slotBox.width);
    expect(titleBox.x - (badgeBox.x + badgeBox.width)).toBeGreaterThan(8);
    await slot.hover();
    await expect(page.getByRole("tooltip")).toContainText("5 harnesses:");
    await expect(page.getByRole("tooltip")).toContainText("Antigravity");
    const hidden = detail.locator("[data-slot=harness-overflow]");
    await expect(hidden).toHaveText("+1");
    await hidden.hover();
    await expect(page.getByRole("tooltip")).toHaveText("Antigravity");
    await expect(detail.locator("[data-slot=group-harness-eyebrow]")).toContainText("(2 nodes · 7 services)");

    const slots = detail.getByRole("meter").locator("[data-slot=concurrency-slot]");
    await expect(slots).toHaveCount(12);
    await expect(slots.first()).toHaveAttribute("data-state", "active");
    const [first, second] = [await slots.nth(0).boundingBox(), await slots.nth(1).boundingBox()];
    expect(second!.x - (first!.x + first!.width)).toBeGreaterThanOrEqual(5);
    await aligned(detail.locator("[data-slot=limit-node-badge]"), "left");
    await aligned(detail.locator("[data-slot=limit-member-state]"), "left");
    const remoteRow = detail.locator(cMember).filter({ hasText: longAlias });
    await expect(remoteRow.getByText("provider", { exact: true })).toBeVisible();
    await expect(remoteRow.getByText("windows-node-with-a-long-original-name-for-testing", { exact: true })).toBeVisible();
    await expectUnclippedMemberRows(detail.locator(cMember));
    const modelTitle = remoteRow.locator("[data-slot=scrolling-title]").filter({ hasText: longModel });
    const modelText = modelTitle.locator("[data-slot=scrolling-title-text]");
    await expect(modelTitle).toHaveAttribute("data-overflow", "true");
    await remoteRow.getByRole("button", { name: "Move" }).hover();
    await expect(modelText).toHaveCSS("transform", "none");
    await modelTitle.hover();
    await expect(modelText).not.toHaveCSS("transform", "none");
    const viewport = detail.locator("[data-slot=limit-member-list] > [data-slot=scroll-area-viewport]");
    const rowHeights = await detail.locator(cMember).evaluateAll(rows => rows.map(row => row.getBoundingClientRect().height));
    const viewportHeight = await viewport.evaluate(node => node.clientHeight);
    const sixRows = rowHeights.slice(0, 6).reduce((sum, height) => sum + height, 0);
    expect(viewportHeight).toBeCloseTo(sixRows, 0);
    expect(await viewport.evaluate(node => node.scrollHeight - node.clientHeight)).toBeGreaterThan(0);
    await expect(detail.locator("[data-slot=limit-member-list] > [data-slot=scroll-area-scrollbar]")).toHaveCSS("opacity", "1");

    if (width === 390) {
      const nameField = detail.getByRole("textbox", { name: "Group name" });
      const nameForm = detail.locator("[data-slot=inline-group-name]");
      const actions = nameForm.locator("[data-slot=inline-actions]");
      await expect(actions).toBeHidden();
      const pristine = (await nameField.boundingBox())!;
      expect(pristine.width).toBeCloseTo((await nameForm.boundingBox())!.width, 0);
      await nameField.fill("Editing a long group name");
      const editing = (await nameField.boundingBox())!;
      const save = (await actions.getByRole("button", { name: "Save" }).boundingBox())!;
      expect(editing.width).toBe(pristine.width);
      expect(save.x).toBe(editing.x);
      expect(save.y - (editing.y + editing.height)).toBeLessThan(10);
      await nameField.press("Escape");
      await expect(nameField).toHaveValue(longGroup);
      await expect(actions).toBeHidden();
    }

    for (const [name, status] of [["High capacity", "Running"], ["Idle capacity", "Idle"]]) {
      await nav.getByRole("button", { name: new RegExp(name) }).click();
      const meter = page.getByRole("region", { name, exact: true }).getByRole("meter");
      await expect(meter).toContainText(status);
      await expect(meter.locator("[data-slot=concurrency-slot]")).toHaveCount(0);
    }
    await page.locator(toolbar).getByRole("radio", { name: /Cooling groups/ }).click();
    await page.locator(kSidebar).getByRole("button", { name: /Distributed concurrency/ }).click();
    const cooling = page.getByRole("region", { name: longGroup, exact: true });
    await aligned(page.locator(kSidebar).locator("[data-slot=harness-slot]"), "left");
    await aligned(page.locator(kSidebar).locator("[data-slot=cooling-member-count]"), "right");
    await aligned(cooling.locator("[data-slot=limit-node-badge]"), "left");
    await aligned(cooling.locator("[data-slot=limit-member-state]"), "left");
    await expectUnclippedMemberRows(cooling.locator(kMember));
    await cooling.getByRole("button", { name: "Add services" }).click();
    const picker = page.getByRole("dialog", { name: /Add model services/ });
    await aligned(picker.locator("[data-slot=limit-member-state]"), "left");
    await expectNoSidewaysScroll(page);
  });
});
