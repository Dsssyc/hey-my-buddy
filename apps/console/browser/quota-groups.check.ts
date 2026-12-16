import { expect } from "@playwright/test";
import { contrastOf, expectNoSidewaysScroll, expectTextUncut, open, test } from "./preview";

const toolbar = "[data-slot=quota-toolbar]";
const panel = "[data-slot=quota-group]";
const member = "[data-slot=quota-member]";
const windows = "00000000-0000-4000-8000-000000000046";

test.beforeEach(async ({ context }, testInfo) => {
  await context.setExtraHTTPHeaders({ "X-HMB-Preview-Case": `nodes-${testInfo.testId}` });
});

test.describe("quota writes", () => {
  test.use({ locale: "en-US", colorScheme: "dark", reducedMotion: "reduce", viewport: { width: 1280, height: 950 } });

  test("moves across nodes by drag and keyboard, and splits into its own group", async ({ page }) => {
    await open(page, "#buddies/quota");
    const shared = page.getByRole("region", { name: "Codex subscription", exact: true });
    const destination = page.getByRole("region", { name: "DeepSeek Flash", exact: true });
    const service = `${member}[data-member-node="${windows}"]`;
    await expect(shared.locator(member)).toHaveCount(2);
    await expect(shared.getByRole("meter")).toHaveAttribute("aria-valuetext", "2 of 2 in use");
    await expect(shared.getByRole("button", { name: "Delete group" })).toBeDisabled();

    await shared.locator(service).dragTo(destination.getByRole("heading"));
    await expect(destination.locator(service)).toHaveCount(1);
    await expect(shared.locator(service)).toHaveCount(0);
    const move = destination.locator(service).getByRole("button", { name: "Move" });
    await move.focus();
    await page.keyboard.press("Enter");
    const dialog = page.getByRole("dialog", { name: "Move model service" });
    const choose = dialog.getByRole("button", { name: "Codex subscription" });
    // The first target is focused by the dialog and Enter activates it.
    await expect(choose).toBeFocused();
    await page.keyboard.press("Enter");
    await expect(dialog).toHaveCount(0);
    await expect(shared.locator(service)).toHaveCount(1);

    const dataTransfer = await page.evaluateHandle(() => new DataTransfer());
    await shared.locator(service).dispatchEvent("dragstart", { dataTransfer });
    const split = page.getByText("Drop here to split into a new group", { exact: true });
    await split.dispatchEvent("dragover", { dataTransfer });
    await expect(split).toHaveAttribute("data-drop-active", "true");
    await split.dispatchEvent("drop", { dataTransfer });
    const newGroup = page.getByRole("region", { name: "gpt-5-codex · Windows lab", exact: true });
    await expect(newGroup.locator(service)).toHaveCount(1);
    await expect(shared.locator(service)).toHaveCount(0);
  });

  test("creates, validates, edits and deletes groups and clears a cooling deadline", async ({ page }) => {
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
    await expect(edited).toHaveCount(0);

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
    test("keeps flat members, visible occupancy and legible controls", async ({ page }) => {
      await page.addInitScript(value => localStorage.setItem("hey-my-buddy.console.theme", value), theme);
      await open(page, "#buddies/quota");
      await expect(page.locator(panel).first()).toBeVisible();
      await expect(page.locator("select")).toHaveCount(0);
      await expect(page.locator(`${panel} ${panel}`)).toHaveCount(0);
      for (const row of await page.locator(`${panel} ${member}`).all()) await expect(row).toHaveCSS("border-radius", "0px");
      await expectTextUncut(page.locator(`${panel} h2, ${panel} [data-slot=quota-node-badge]`));
      const shared = page.getByRole("region", { name: "Codex subscription", exact: true });
      expect(await contrastOf(shared.getByRole("heading"))).toBeGreaterThan(4.5);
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
