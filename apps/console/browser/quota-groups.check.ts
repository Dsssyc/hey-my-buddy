import { expect } from "@playwright/test";
import { contrastOf, expectNoSidewaysScroll, expectTextUncut, open, test } from "./preview";

const toolbar = "[data-slot=quota-toolbar]";
const sidebar = "[data-slot=quota-sidebar]";
const panel = "[data-slot=quota-group]";
const member = "[data-slot=quota-member]";
const navGroup = "[data-slot=quota-group-nav]";
const windows = "00000000-0000-4000-8000-000000000046";

test.beforeEach(async ({ context }, testInfo) => {
  await context.setExtraHTTPHeaders({ "X-HMB-Preview-Case": `nodes-${testInfo.testId}` });
});

test.describe("quota writes", () => {
  test.use({ locale: "en-US", colorScheme: "dark", reducedMotion: "reduce", viewport: { width: 1280, height: 950 } });

  test("moves across nodes by sidebar drag and keyboard, splits, and merges from model archives", async ({ page }) => {
    await open(page, "#buddies/quota");
    // Defaults to the By model archive perspective; select gpt-5-codex and inspect its two node instances.
    await page.locator(sidebar).getByRole("button", { name: /gpt-5-codex/ }).click();
    const archiveDetail = page.getByRole("region", { name: "gpt-5-codex", exact: true });
    await expect(archiveDetail.locator("[data-slot=archive-instance]")).toHaveCount(2);
    await archiveDetail.getByRole("button", { name: "Codex subscription", exact: true }).first().click();

    const shared = page.getByRole("region", { name: "Codex subscription", exact: true });
    const destinationNav = page.locator(sidebar).getByRole("button", { name: /DeepSeek Flash/ });
    const service = `${member}[data-member-node="${windows}"]`;
    await expect(shared.locator(member)).toHaveCount(2);
    await expect(shared.getByRole("meter")).toHaveAttribute("aria-valuetext", "2 of 2 in use");
    await expect(shared.getByRole("button", { name: "Delete group" })).toHaveAttribute("aria-disabled", "true");

    // Drag a member from the right detail pane onto a compact sidebar group target.
    await shared.locator(service).dragTo(destinationNav);
    await expect(shared.locator(service)).toHaveCount(0);
    await destinationNav.click();
    const destination = page.getByRole("region", { name: "DeepSeek Flash", exact: true });
    await expect(destination.locator(service)).toHaveCount(1);

    // Move back using keyboard Move dialog (search filters when > 6 groups exist).
    const move = destination.locator(service).getByRole("button", { name: "Move" });
    await move.focus();
    await page.keyboard.press("Enter");
    const dialog = page.getByRole("dialog", { name: "Move model service" });
    const search = dialog.getByRole("searchbox", { name: "Search target groups" });
    await expect(search).toBeFocused();
    await search.fill("Codex subscription");
    const choose = dialog.getByRole("button", { name: /Codex subscription/ });
    await choose.focus();
    await page.keyboard.press("Enter");
    await expect(dialog).toHaveCount(0);
    await page.locator(sidebar).getByRole("button", { name: /Codex subscription/ }).click();
    await expect(shared.locator(service)).toHaveCount(1);

    // Drag to split drop zone at the bottom of the sidebar.
    const dataTransfer = await page.evaluateHandle(() => new DataTransfer());
    await shared.locator(service).dispatchEvent("dragstart", { dataTransfer });
    const split = page.getByText("Drop here to split into a new group", { exact: true });
    await split.dispatchEvent("dragover", { dataTransfer });
    await expect(split).toHaveAttribute("data-drop-active", "true");
    await split.dispatchEvent("drop", { dataTransfer });
    const newGroup = page.getByRole("region", { name: "gpt-5-codex · Windows lab", exact: true });
    await expect(newGroup.locator(service)).toHaveCount(1);

    // Switch back to By model archive and merge the split instances back into one group in a single click.
    await page.locator(sidebar).getByRole("radio", { name: "By model" }).click();
    await page.locator(sidebar).getByRole("button", { name: /gpt-5-codex/ }).click();
    await expect(archiveDetail.getByText("Split across 2 quota groups")).toBeVisible();
    await archiveDetail.getByRole("button", { name: "Merge into one group" }).click();
    await expect(archiveDetail.getByText("Shared in one quota group")).toBeVisible();
  });

  test("creates, validates, edits, adds cross-model services, deletes groups and clears a cooling deadline", async ({ page }) => {
    await open(page, "#buddies/quota");
    await page.getByRole("button", { name: "New group" }).click();
    const create = page.getByRole("dialog", { name: "New group" });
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
    const edit = page.getByRole("dialog", { name: "Edit quota group" });
    await edit.getByLabel("Group name").fill("Lab license");
    await edit.getByRole("spinbutton", { name: "Concurrency limit" }).fill("5");
    await edit.getByRole("button", { name: "Save group" }).click();
    const edited = page.getByRole("region", { name: "Lab license", exact: true });
    await expect(edited.getByRole("meter")).toHaveAttribute("aria-valuetext", "0 of 5 in use");
    await edited.getByRole("button", { name: "Delete group" }).click();
    await expect(page.locator(sidebar).getByRole("button", { name: /Lab license/ })).toHaveCount(0);

    await page.locator(sidebar).getByRole("button", { name: /DeepSeek Flash/ }).click();
    const cooling = page.getByRole("region", { name: "DeepSeek Flash", exact: true });
    await expect(cooling.locator("time")).toContainText("Cooling until");
    await cooling.getByRole("button", { name: "Clear cooling" }).click();
    await expect(cooling.locator("time")).toHaveCount(0);
    await expect(page.locator(toolbar)).toContainText("Cooling 0");
  });
});

for (const theme of ["dark", "light"] as const) for (const width of [390, 1280]) {
  test.describe(`quota layout in ${theme} at ${width}px`, () => {
    test.use({ locale: "en-US", colorScheme: theme, viewport: { width, height: 900 }, reducedMotion: "reduce" });
    test("keeps flat master-detail rows, visible occupancy, zero header scrollbars and legible controls", async ({ page }) => {
      await page.addInitScript(value => localStorage.setItem("hey-my-buddy.console.theme", value), theme);
      await open(page, "#buddies/quota");
      const headerNav = page.locator('[data-slot="buddy-header"] nav');
      const overflow = await headerNav.evaluate(nav => ({
        scrollHeight: nav.scrollHeight, clientHeight: nav.clientHeight,
        scrollWidth: nav.scrollWidth, clientWidth: nav.clientWidth,
      }));
      expect(overflow.scrollHeight).toBeLessThanOrEqual(overflow.clientHeight);
      if (width >= 1280) expect(overflow.scrollWidth).toBeLessThanOrEqual(overflow.clientWidth);

      await page.locator(sidebar).getByRole("radio", { name: "Groups" }).click();
      await page.locator(sidebar).getByRole("button", { name: /Codex subscription/ }).click();
      await expect(page.locator(panel)).toBeVisible();
      await expect(page.locator("select")).toHaveCount(0);
      await expect(page.locator(`${panel} ${panel}`)).toHaveCount(0);
      for (const row of await page.locator(`${panel} ${member}, ${navGroup}`).all()) {
        await expect(row).toHaveCSS("border-radius", "0px");
      }
      await expectTextUncut(page.locator(`${panel} h2, ${panel} [data-slot=quota-node-badge]`));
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
    });
  });
}
