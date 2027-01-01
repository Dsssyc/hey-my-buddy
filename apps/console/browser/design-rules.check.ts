import { mkdirSync } from "node:fs";
import { join } from "node:path";
import { expect } from "@playwright/test";
import { screenshots as shots, expectNoSidewaysScroll, open, settle, test } from "./preview";

const macro = "macro-11111111-1111-4111-8111-111111111111";
const views = [
  { name: "tasks", hash: `#tasks/${macro}`, ready: "[data-slot=timeline-tracks]" },
  { name: "detail", hash: `#tasks/${macro}/preview-run-a3/3`, ready: "[data-slot=task-detail]" },
  { name: "buddies", hash: "#buddies", ready: "[data-slot=catalogue-controls]" },
  { name: "mesh", hash: "#mesh", ready: "[data-slot=node-inspector]" },
  { name: "settings", hash: "#settings", ready: "[data-slot=settings-page]" },
  { name: "drawer", hash: "#buddies", ready: "[data-slot=catalogue-controls]" },
  { name: "dialog", hash: `#tasks/${macro}`, ready: "[data-slot=timeline-tracks]" },
];

for (const width of [1280, 390]) for (const theme of ["light", "dark"] as const) {
  test.describe(`shared design rules at ${width}px in ${theme}`, () => {
    test.use({ locale: "zh-CN", viewport: { width, height: 900 }, colorScheme: theme, reducedMotion: "reduce", deviceScaleFactor: 2 });
    for (const view of views) test(view.name, async ({ page, context }) => {
      await page.clock.setFixedTime(new Date("2026-09-27T10:00:00.000Z"));
      await page.addInitScript(value => localStorage.setItem("hey-my-buddy.console.theme", value), theme);
      if (view.name === "mesh") {
        await context.setExtraHTTPHeaders({ "X-HMB-Preview-Case": `mesh-design-${width}-${theme}` });
        await page.route("**/api/nodes/live", async route => {
          const response = await route.fetch();
          const live = await response.json();
          const bridgeId = live.bridges[0].bridgeId;
          await route.fulfill({ response, json: { ...live, activeInvites: [{
            bridgeId, direction: "one-way", inviteId: "synthetic-pairing", expiresAt: Date.parse("2026-09-27T10:09:42Z") / 1000,
          }] } });
        });
      }
      await open(page, view.hash);
      await page.locator(view.ready).first().waitFor();
      if (view.name === "mesh") {
        const stage = page.locator("[data-slot=mesh-stage]");
        const inspector = page.locator(view.ready);
        await expect(stage.locator(".mesh-canvas-actions").getByRole("button")).toHaveText(["添加桥接", "加入 Mesh", "接入设备"]);
        const timer = inspector.getByRole("timer");
        await expect(timer).toHaveText("09:42");
        await expect(timer).toHaveCSS("font-variant-numeric", "tabular-nums");
        await expect(inspector.locator(".node-pairing-active")).toHaveCSS("border-radius", "0px");
      }
      if (view.name === "drawer") await page.getByRole("button", { name: "local / codex / openai / gpt-5-codex", exact: true }).click();
      if (view.name === "dialog") {
        const list = page.getByRole("region", { name: "宏任务列表" });
        if (!await list.isVisible()) await page.locator('[data-slot="macro-overview-header"]').getByRole("button", { name: "‹ 宏任务" }).click();
        const row = list.locator(`[data-macro-task-id="${macro}"]`);
        const more = row.locator('[data-slot="macro-menu-button"]');
        await row.hover();
        await more.hover();
        await page.waitForTimeout(700);
        await expect(page.getByRole("tooltip")).toHaveCount(0);
        await more.click();
        await expect(page.locator('[data-slot="macro-entry-menu"]')).toHaveCSS("border-radius", "6px");
        await page.getByRole("menuitem", { name: "结束", exact: true }).click();
        await page.getByRole("dialog").waitFor();
      }
      await settle(page);
      mkdirSync(shots, { recursive: true });
      await page.screenshot({ path: join(shots, `${view.name}-${width}-${theme}.png`), fullPage: true, animations: "disabled" });
      await expectNoSidewaysScroll(page);
      // This uses the built CSS: inheritance and the reset matter as much as
      // the classes a component declares. Hidden rulers are excluded.
      const violations = await page.locator("body *").evaluateAll(nodes => nodes.flatMap(node => {
        if (!(node instanceof HTMLElement || node instanceof SVGElement) || !node.getClientRects().length) return [];
        const css = getComputedStyle(node);
        if (css.visibility === "hidden" || !node.textContent?.trim()) return [];
        const size = parseFloat(css.fontSize);
        if ([12, 14, 16, 18].includes(size) || node.closest(".mesh-canvas") ||
            size === 13 && node.closest('[data-slot="macro-entry"], [data-slot="macro-filter-tabs"]') ||
            size === 12.5 && node.closest('[data-slot="macro-group-more"]')) return [];
        return [`${node.tagName}: ${css.fontSize}`];
      }));
      expect(violations, "shared type sizes, with 13px macro entries and filters, and 12.5px group paging only inside those controls").toEqual([]);
      await expect(page.locator("[title]")).toHaveCount(0);
      const heights = await page.locator('[data-slot="button"], [data-slot="input"], [data-slot="select-trigger"], [data-slot="segmented"]').evaluateAll(nodes => nodes
        .filter(node => node.getClientRects().length)
        .map(node => ({ text: node.textContent?.trim(), height: node.getBoundingClientRect().height }))
        .filter(({ height }) => height !== 28 && height !== 32));
      expect(heights, "controls use the two shared heights").toEqual([]);
      const structuralRadii = await page.locator('[data-slot="macro-list"], [data-slot="timeline-tracks"], [data-slot="task-detail"], [data-slot="settings-page"], [data-slot="nodes-workspace"], [data-slot="node-inspector"]').evaluateAll(nodes => nodes
        .filter(node => node.getClientRects().length)
        .map(node => ({ slot: node.getAttribute("data-slot"), radius: getComputedStyle(node).borderRadius }))
        .filter(({ radius }) => radius !== "0px"));
      expect(structuralRadii, "page structures remain square").toEqual([]);
      const floatingRadii = await page.locator(".overlay-surface").evaluateAll(nodes => nodes
        .filter(node => node.getClientRects().length)
        .map(node => ({ slot: node.getAttribute("data-slot"), radius: getComputedStyle(node).borderRadius })));
      expect(floatingRadii.every(({ radius }) => radius === "6px"), "floating surfaces share the overlay radius").toBe(true);
      if (view.name === "dialog") expect(floatingRadii.some(({ slot }) => slot === "dialog-content")).toBe(true);
      if (view.name === "mesh") await page.locator(".node-pairing").screenshot({
        path: join(shots, `mesh-pairing-${width}-${theme}.png`), animations: "disabled",
      });
    });
  });
}
