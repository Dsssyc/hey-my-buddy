import { expect, type Locator } from "@playwright/test";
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
    await group.getByRole("button", { name: "Edit" }).click();
    const edit = page.getByRole("dialog", { name: "Edit concurrency group" });
    await edit.getByLabel("Group name").fill("Lab license");
    await edit.getByRole("spinbutton", { name: "Concurrency limit" }).fill("5");
    await edit.getByRole("button", { name: "Save group" }).click();
    const edited = page.getByRole("region", { name: "Lab license", exact: true });
    await expect(edited.getByRole("meter")).toHaveAttribute("aria-valuetext", "0 of 5 in use");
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

    await createdPool.getByRole("button", { name: "Dissolve group" }).click();
    const dissolve = page.getByRole("dialog", { name: /Dissolve cooling group/ });
    await dissolve.getByRole("button", { name: "Dissolve" }).click();
    await expect(page.locator(kSidebar).getByRole("button", { name: /Codex Bucket/ })).toHaveCount(0);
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
      const fill = await meter.locator(":scope > span").evaluate(element => {
        const style = getComputedStyle(element);
        return { fill: style.backgroundColor, track: getComputedStyle(element.parentElement!).backgroundColor };
      });
      expect(fill.fill).not.toBe(fill.track);
      const channels = fill.fill.match(/\d+(?:\.\d+)?/g)?.map(Number) ?? [];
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
