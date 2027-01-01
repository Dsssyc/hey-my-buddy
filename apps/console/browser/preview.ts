import { test as base, expect, type BrowserContext, type Locator, type Page } from "@playwright/test";
import { fileURLToPath } from "node:url";

/** All browser captures stay inside the app's own test results, regardless of the runner's cwd. */
export const screenshots = fileURLToPath(new URL("../test-results/shots", import.meta.url));

/**
 * Every check also fails on a page error or an error in the browser console,
 * which is where a refusal by the content security policy is reported.
 * https://playwright.dev/docs/test-fixtures
 */
export const test = base.extend({
  page: async ({ page }, use) => {
    const errors: string[] = [];
    page.on("pageerror", error => errors.push(String(error)));
    page.on("console", message => { if (message.type() === "error") errors.push(`${message.text()} (${message.location().url})`); });
    await page.route("**/api/published-version", route => route.fulfill({ json: { publishedVersion: null, checkedAt: null } }));
    await use(page);
    // Let in-flight synthetic response handlers finish before the page is disposed.
    await page.unrouteAll({ behavior: "wait" });
    expect(errors, "errors reported by the page").toEqual([]);
  },
});

/** Opens a console page and refuses anything that is not the synthetic preview. */
export async function open(page: Page, hash: string): Promise<void> {
  const response = await page.goto(hash);
  expect(response?.headers()["x-hey-my-buddy-preview"]).toBe("synthetic-fixture-data");
  const navigation = page.getByRole("navigation").first();
  const startupError = page.locator('main > p[role="alert"]');
  await navigation.or(startupError).first().waitFor();
  if (await startupError.isVisible()) throw new Error(`Synthetic console startup failed: ${await startupError.innerText()}`);
}

/** Give the Mesh view its own synthetic mesh and verify that its live surface is in use. */
export async function openNodes(page: Page, context: BrowserContext, caseId: string, configured: boolean) {
  await context.setExtraHTTPHeaders({ "X-HMB-Preview-Case": `${configured ? "mesh" : "single"}-${caseId}` });
  if (!configured) {
    await page.addInitScript(() => localStorage.setItem("hey-my-buddy.console.view.mesh.enabled", "true"));
  }
  const read = page.waitForResponse(response => new URL(response.url()).pathname === "/api/nodes/live");
  await open(page, "#mesh");
  const response = await read;
  expect(response.ok()).toBe(true);
  expect(response.headers()["x-hey-my-buddy-preview"]).toBe("synthetic-fixture-data");
  expect(((await response.json()).bridges as unknown[]).length > 0).toBe(configured);
  const inspector = page.locator('[data-slot="node-inspector"]');
  await expect(inspector).toBeVisible();
  return { inspector, canvas: page.locator('[data-slot="mesh-canvas"]'), stage: page.locator('[data-slot="mesh-stage"]') };
}

/** Expand the detail's full timeline before interacting with its slices or ruler. */
export async function expandDetailTimeline(page: Page): Promise<void> {
  const toggle = page.locator('[data-slot="timeline-toggle"]');
  await expect(toggle).toHaveAttribute("aria-expanded", "false");
  await toggle.click();
  await expect(toggle).toHaveAttribute("aria-expanded", "true");
  await settle(page);
}

/** Open the timeline key after navigating to a macro task. */
export async function openLegend(page: Page): Promise<Locator> {
  await page.locator('[data-slot="legend-trigger"]').click();
  const legend = page.locator('[data-slot="timeline-legend"]');
  await expect(legend).toBeVisible();
  return legend;
}

type Box = { name: string; left: number; top: number; right: number; bottom: number };

async function boxes(items: Locator): Promise<Box[]> {
  return items.evaluateAll(elements => elements.map(element => {
    const { left, top, right, bottom } = element.getBoundingClientRect();
    return { name: (element.textContent ?? "").trim().slice(0, 40) || element.tagName, left, top, right, bottom };
  }));
}

/** Every item lies inside the frame, and no two of them share a pixel. */
export async function expectWholeAndApart(frame: Locator, items: Locator): Promise<void> {
  const [outer] = await boxes(frame);
  const inner = await boxes(items);
  expect(inner.length).toBeGreaterThan(0);
  for (const box of inner) {
    expect(box.right - box.left, `${box.name} has no width`).toBeGreaterThan(0);
    expect(box.left >= outer.left - 0.5 && box.right <= outer.right + 0.5 && box.top >= outer.top - 0.5 && box.bottom <= outer.bottom + 0.5,
      `${box.name} leaves its frame: ${JSON.stringify(box)} outside ${JSON.stringify(outer)}`).toBe(true);
  }
  for (let first = 0; first < inner.length; first++) for (let second = first + 1; second < inner.length; second++) {
    const a = inner[first], b = inner[second];
    expect(a.right <= b.left + 0.5 || b.right <= a.left + 0.5 || a.bottom <= b.top + 0.5 || b.bottom <= a.top + 0.5,
      `${a.name} and ${b.name} overlap`).toBe(true);
  }
}

/** The text of every item is fully drawn: nothing is cut off or replaced by an ellipsis. */
export async function expectTextUncut(items: Locator): Promise<void> {
  const cut = await items.evaluateAll(elements => elements
    .filter(element => element.scrollWidth > element.clientWidth + 1 || element.scrollHeight > element.clientHeight + 1)
    .map(element => (element.textContent ?? "").trim().slice(0, 40)));
  expect(cut, "text cut off").toEqual([]);
}

/**
 * Wait for bounded layout/colour motion, leaving long title-reading transitions
 * running. A frame is let pass first: a click's motion exists from the next one.
 */
export async function settle(page: Page): Promise<void> {
  await page.evaluate(async () => {
    await new Promise(resolve => requestAnimationFrame(resolve));
    await Promise.all(document.getAnimations()
      .filter(animation => {
        const effect = animation.effect as KeyframeEffect | null;
        return effect?.getComputedTiming().endTime !== Infinity &&
          !(effect?.target?.matches('[data-slot="scrolling-title-text"]') && Number(effect.getComputedTiming().duration) > 200);
      })
      .map(animation => animation.finished.catch(() => undefined)));
  });
}

/** The page itself never scrolls sideways. */
export async function expectNoSidewaysScroll(page: Page): Promise<void> {
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
  expect(overflow, "the page scrolls sideways").toBeLessThanOrEqual(0);
}

/** The contrast between an element's text colour and the first opaque background behind it. */
export async function contrastOf(target: Locator): Promise<number> {
  const measure = (node: Node) => {
    const base = node as Element;
    const parse = (value: string) => {
      const parts = value.match(/[\d.]+/g)!.map(Number);
      return { rgb: parts.slice(0, 3), alpha: parts.length > 3 ? parts[3] : 1 };
    };
    const luminance = (rgb: number[]) => {
      const [r, g, b] = rgb.map(channel => {
        const share = channel / 255;
        return share <= 0.03928 ? share / 12.92 : ((share + 0.055) / 1.055) ** 2.4;
      });
      return 0.2126 * r + 0.7152 * g + 0.0722 * b;
    };
    let behind = [255, 255, 255];
    for (let element: Element | null = base; element; element = element.parentElement) {
      const background = parse(getComputedStyle(element).backgroundColor);
      if (background.alpha === 1) { behind = background.rgb; break; }
    }
    const [lighter, darker] = [luminance(parse(getComputedStyle(base).color).rgb), luminance(behind)].sort((a, b) => b - a);
    return (lighter + 0.05) / (darker + 0.05);
  };
  return target.evaluate(measure);
}

/** What the catalogue's toolbar is made of, as items that take room: the search, the filters and the two actions. */
export const TOOLBAR_ITEMS = "[data-slot=catalogue-controls] > input, [data-slot=catalogue-filters], [data-slot=catalogue-actions] > button";
