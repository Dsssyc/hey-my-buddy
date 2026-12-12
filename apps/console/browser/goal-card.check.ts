import { expect, type Locator } from "@playwright/test";
import { mkdir, writeFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";
import { open, settle, test } from "./preview";

const macro = "macro-11111111-1111-4111-8111-111111111111";
const captures = fileURLToPath(new URL("../../../tmp/console-header/goals", import.meta.url));
const body = "让黑板靠 Git 里的项目标记认仓库，路径只用来找到它；宏任务有一份可修改、留历史的目标说明；没有任务的空壳在删除失败或中断之后仍能证明归属。\n\n### 做到\n\n- 三项随 0.59.0 一次升级装上，日常黑板的存量都转换过来\n- 搬家、拷贝与新 clone 的情形都有真实 Git 的测试\n\n### 不做\n\n- 没有 Git 的文件夹的入口\n- 把位置记成第二份身份";
const goals = [
  { body, revision: 3, createdAt: "2026-11-01T06:02:00Z" },
  { body: "让黑板靠 Git 里的项目标记认仓库。\n\n第二版的完整说明。", revision: 2, createdAt: "2026-11-01T02:31:00Z" },
  { body: "下一个存储批：有 Git 时仓库靠标记认。\n\n第一版的完整说明。", revision: 1, createdAt: "2026-10-31T19:41:00Z" },
];

async function expectHistoryPadding(card: Locator) {
  const padding = await card.locator('.goal-version[aria-pressed="true"]').evaluate(element => {
    const row = element.getBoundingClientRect();
    const dot = element.querySelector(".goal-version-dot")!.getBoundingClientRect();
    const text = element.querySelector(".goal-version-dot + span")!.getBoundingClientRect();
    return {
      dotInside: dot.left >= row.left && dot.right <= row.right && dot.top >= row.top && dot.bottom <= row.bottom,
      dotLeft: dot.left - row.left,
      textTop: text.top - row.top,
    };
  });
  expect(padding.dotInside, "the selected version's background contains its dot").toBe(true);
  expect(padding.dotLeft, "the selected version's dot has a left inset").toBeGreaterThanOrEqual(8);
  expect(padding.textTop, "the selected version's text has a top inset").toBeGreaterThanOrEqual(6);
}

for (const scene of [
  { language: "zh", theme: "dark", width: 1280 },
  { language: "zh", theme: "light", width: 1280 },
  { language: "en", theme: "dark", width: 390 },
]) test(`goal sheet and captures ${scene.language}-${scene.theme}-${scene.width}`, async ({ page }) => {
  const name = `${scene.language}-${scene.theme}-${scene.width}`;
  await page.setViewportSize({ width: scene.width, height: 850 });
  await page.emulateMedia({ reducedMotion: "no-preference" });
  await page.addInitScript(scene => {
    localStorage.setItem("hey-my-buddy.console.theme", scene.theme);
    localStorage.setItem("hey-my-buddy.language", scene.language);
  }, scene);
  let reads = 0;
  await page.route(`**/api/macro-tasks/${macro}/timeline?*`, async route => {
    const response = await route.fetch(); const data = await response.json();
    data.macroTask.goal = goals[0];
    data.macroTask.title = "存储批：仓库身份、目标说明、空壳归属";
    await route.fulfill({ response, json: data });
  });
  await page.route(`**/api/macro-tasks/${macro}/goals`, async route => {
    reads++; await route.fulfill({ json: { macroTaskId: macro, goals } });
  });
  await open(page, `#tasks/${macro}`);
  const trigger = page.locator('[data-slot="macro-goal-trigger"]');
  await expect(trigger).toBeVisible();
  await expect(trigger.locator("svg.lucide-target")).toHaveCount(1);
  const header = page.locator('[data-slot="macro-overview-header"]');
  const facts = header.locator('[data-slot="macro-overview-facts"]');
  await expect(facts.locator("dt")).toHaveText(scene.language === "zh" ? ["仓库", "历时", "ID"] : ["Repository", "Elapsed", "ID"]);
  expect(reads).toBe(0);
  await mkdir(captures, { recursive: true });
  await page.screenshot({ path: `${captures}/${name}-closed.png` });
  const elapsedTrigger = facts.getByRole("button", { name: scene.language === "zh" ? "时间统计" : "Time statistics", exact: true });
  await elapsedTrigger.click();
  const elapsedCard = page.locator('[data-slot="popover-content"]:has([data-slot="time-stats-body"])');
  await expect(elapsedCard).toBeVisible();
  await expect(elapsedCard).toHaveAttribute("data-reveal-ready", "true");
  await elapsedCard.evaluate(element => { for (const animation of element.getAnimations()) animation.finish(); });
  await expect(elapsedCard).toHaveCSS("--reveal-progress", "1");
  const elapsedBox = (await elapsedTrigger.boundingBox())!;
  const elapsedGap = (await elapsedCard.boundingBox())!.y - elapsedBox.y - elapsedBox.height;
  await page.keyboard.press("Escape");
  await expect(elapsedCard).toBeHidden();
  const before = await header.boundingBox();
  // Pause the actual CSS opening transition at its midpoint as soon as it starts,
  // so a slow initial Playwright round-trip cannot outlive the 200ms reveal.
  await page.evaluate(() => {
    const pauseReveal = (event: TransitionEvent) => {
      const target = event.target;
      if (!(target instanceof HTMLElement) || target.dataset.slot !== "macro-goal-card" || event.propertyName !== "--reveal-progress") return;
      const reveal = target.getAnimations().find(animation =>
        animation instanceof CSSTransition && animation.transitionProperty === event.propertyName);
      if (!reveal) return;
      document.removeEventListener("transitionrun", pauseReveal, true);
      reveal.pause();
      reveal.currentTime = 100;
    };
    document.addEventListener("transitionrun", pauseReveal, true);
  });
  await trigger.click();
  const card = page.locator('[data-slot="macro-goal-card"]');
  await expect(card).toBeFocused();
  await expect(card.locator("strong, h3").first()).toBeVisible();
  await expect.poll(() => card.evaluate(element => {
    const progress = Number(getComputedStyle(element).getPropertyValue("--reveal-progress"));
    return {
      ready: element.getAttribute("data-reveal-ready"),
      paused: element.getAnimations().some(animation =>
        animation instanceof CSSTransition && animation.transitionProperty === "--reveal-progress" &&
        animation.playState === "paused"),
      midReveal: progress > 0 && progress < 1,
    };
  })).toEqual({ ready: "true", paused: true, midReveal: true });
  await page.screenshot({ path: `${captures}/${name}-mid.png` });
  const middle = await card.evaluate(element => ({ progress: Number(getComputedStyle(element).getPropertyValue("--reveal-progress")), clip: getComputedStyle(element).clipPath }));
  expect(middle.progress).toBeGreaterThan(0); expect(middle.progress).toBeLessThan(1);
  // Only the bottom of the full-width sheet is revealed; the green line alone expands sideways.
  const insets = middle.clip.slice("inset(".length, -1).split(" round ")[0]!.match(/calc\([^)]*\)|[^\s]+/g)!;
  expect(insets[1], "the sheet's right edge is never clipped").toBe("0px");
  expect(insets[3] ?? insets[1], "the sheet's left edge is never clipped").toBe("0px");
  expect(await card.evaluate(element => {
    const paragraph = element.querySelector('[data-slot="macro-goal-body"] p')!;
    const range = document.createRange(); range.setStart(paragraph.firstChild!, 0); range.setEnd(paragraph.firstChild!, 1);
    const glyph = range.getBoundingClientRect();
    return paragraph.contains(document.elementFromPoint(glyph.x + glyph.width / 2, glyph.y + glyph.height / 2));
  }), "the first character of the goal remains visible mid-animation").toBe(true);
  await card.evaluate(element => { for (const animation of element.getAnimations()) animation.finish(); });
  await expectHistoryPadding(card);
  const typography = await card.evaluate(element => {
    const frame = element.getBoundingClientRect();
    const body = element.querySelector('[data-slot="macro-goal-body"]')!;
    const bounds = body.getBoundingClientRect();
    const padding = getComputedStyle(element.querySelector(".goal-main")!);
    const walker = document.createTreeWalker(body, NodeFilter.SHOW_TEXT);
    const textOutside: string[] = [];
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
      if (!node.textContent?.trim()) continue;
      const range = document.createRange(); range.selectNodeContents(node);
      if ([...range.getClientRects()].some(rect => rect.width > 0 && (rect.left < bounds.left - 1 || rect.right > bounds.right + 1))) textOutside.push(node.textContent);
    }
    return {
      leftPadding: padding.paddingLeft, rightPadding: padding.paddingRight,
      inset: bounds.left - frame.left,
      textOutside,
      lists: [...body.querySelectorAll("ul,ol")].map(list => ({
        position: getComputedStyle(list).listStylePosition,
        inside: [...list.querySelectorAll("li")].every(item => {
          const rect = item.getBoundingClientRect(); return rect.left >= bounds.left - 1 && rect.right <= bounds.right + 1;
        }),
      })),
    };
  });
  expect(typography.leftPadding).toBe("24px"); expect(typography.rightPadding).toBe("24px");
  expect(typography.inset).toBeGreaterThanOrEqual(24);
  expect(typography.textOutside, "all goal text stays within the prose column").toEqual([]);
  expect(typography.lists.length).toBeGreaterThan(0);
  expect(typography.lists.every(list => list.position === "inside" && list.inside), "list markers and text stay within the 24px prose inset").toBe(true);
  await page.screenshot({ path: `${captures}/${name}-open.png` });
  expect(await header.boundingBox()).toEqual(before);
  const box = (await card.boundingBox())!;
  const anchor = (await trigger.boundingBox())!;
  expect(Math.abs(box.y - anchor.y - anchor.height - elapsedGap), "the goal and elapsed popovers share the same trigger gap").toBeLessThanOrEqual(1);
  expect(box.x).toBeGreaterThanOrEqual(0); expect(box.x + box.width).toBeLessThanOrEqual(scene.width);
  expect(box.y + box.height).toBeLessThanOrEqual(850);
  expect(await card.evaluate(element => getComputedStyle(element).borderRadius)).toBe("6px");
  expect(await card.locator('[data-current="true"]').count()).toBe(1);
  await card.locator(".goal-version").nth(1).click();
  await expect(card.locator('[data-slot="macro-goal-body"]')).toContainText("第二版的完整说明。");
  await expectHistoryPadding(card);
  await page.keyboard.press("Escape");
  await expect(card).toBeHidden(); await expect(trigger).toBeFocused();
  await page.emulateMedia({ reducedMotion: "reduce" });
  await trigger.click();
  await expect(card).toBeVisible();
  await expect(card).toHaveAttribute("data-reveal-ready", "true");
  await expect(card).toHaveCSS("animation-name", "none");
  await expect(card).toHaveCSS("transition-property", "none");
  await page.locator('[data-slot="macro-overview-header"] h2').first().click();
  await expect(card).toBeHidden();
  // On narrow screens the explicit list button opens the same list in place.
  if (scene.width < 760) await page.getByRole("button", { name: "‹ Macro tasks", exact: true }).click();
  const list = page.locator('[data-slot="macro-list"]:visible');
  await expect(list).toBeVisible();
  const rows = list.locator('[data-slot="macro-entry"]:visible');
  for (const row of await rows.all()) {
    expect((await row.boundingBox())!.height).toBe(28);
    expect(await row.locator("time").count()).toBe(0);
  }
  await page.screenshot({ path: `${captures}/${name}-list.png` });
});

test("reads the synthetic preview's real goal endpoint and confines long content scrolling to the card", async ({ page }) => {
  await page.emulateMedia({ reducedMotion: "reduce" });
  await open(page, `#tasks/${macro}`);
  const trigger = page.locator('[data-slot="macro-goal-trigger"]');
  const response = page.waitForResponse(response => response.url().endsWith(`/api/macro-tasks/${macro}/goals`));
  await trigger.click();
  expect((await response).ok()).toBe(true);
  const card = page.locator('[data-slot="macro-goal-card"]');
  await expect(card.locator(".goal-history")).toHaveCount(0);
  await expect(card.locator(".goal-version")).toHaveCount(0);
  await page.keyboard.press("Escape");
  await page.route(`**/api/macro-tasks/${macro}/goals`, route => route.fulfill({ json: { macroTaskId: macro, goals: [{ ...goals[0], revision: 1, body: body.repeat(30) }] } }));
  await trigger.click();
  const bodyScroll = card.locator('[data-slot="macro-goal-body-scroll"]');
  await expect(card.locator('[data-slot="macro-goal-scroll"] h3').first()).toBeVisible();
  await expect.poll(() => bodyScroll.evaluate(element => element.scrollHeight > element.clientHeight)).toBe(true);
  expect(await page.evaluate(() => document.documentElement.scrollHeight <= innerHeight)).toBe(true);
});

test("keeps the Chinese zoom hint on one line at 1280px and wraps only when its viewport is too narrow", async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 850 });
  await page.emulateMedia({ reducedMotion: "reduce" });
  await page.addInitScript(() => {
    localStorage.setItem("hey-my-buddy.console.theme", "dark");
    localStorage.setItem("hey-my-buddy.language", "zh");
  });
  await open(page, `#tasks/${macro}`);
  const ruler = page.locator('[data-slot="zoom-ruler"]:visible');
  const bounds = (await ruler.boundingBox())!;
  await page.mouse.move(bounds.x + bounds.width - 80, bounds.y + 10);
  const tip = page.locator('[data-slot="tooltip-content"]').filter({ hasText: "滚轮或 + / − 缩放" });
  await expect(tip).toBeVisible();
  const lines = await tip.evaluate(element => {
    const text = document.createRange(); text.selectNodeContents(element.firstChild!);
    return [...text.getClientRects()].filter(rect => rect.width > 0).length;
  });
  expect(lines).toBe(1);
  await mkdir(captures, { recursive: true });
  await page.screenshot({ path: `${captures}/zh-dark-1280-zoom-hint.png` });
  const box = (await tip.boundingBox())!;
  expect(box.x).toBeGreaterThanOrEqual(0); expect(box.x + box.width).toBeLessThanOrEqual(1280);
  await page.mouse.move(0, 0);
  await expect(tip).toBeHidden();
  await page.setViewportSize({ width: 390, height: 850 });
  await settle(page);
  // The narrow timeline puts its row filter above the axis; wait for that layout.
  await expect(ruler).toHaveCSS("display", "block");
  const resized = (await ruler.boundingBox())!;
  const viewport = (await page.locator('[data-slot="timeline-tracks"]').boundingBox())!;
  await page.mouse.move(viewport.x + viewport.width - 30, resized.y + 10);
  await expect(tip).toBeVisible();
  const narrow = (await tip.boundingBox())!;
  expect(narrow.x).toBeGreaterThanOrEqual(0); expect(narrow.x + narrow.width).toBeLessThanOrEqual(390);
});


for (const font of [null, '"Courier New", monospace']) for (const width of [1280, 390]) test(`keeps the information row fixed while the copy icon becomes a checkmark ${width}${font ? " alternate font" : ""}`, async ({ page, context }, testInfo) => {
  await context.grantPermissions(["clipboard-read", "clipboard-write"]);
  await page.setViewportSize({ width, height: 850 });
  await page.emulateMedia({ reducedMotion: "reduce" });
  await page.addInitScript(() => localStorage.setItem("hey-my-buddy.language", "zh"));
  // Hold the initial list response until after navigation: geometry must wait
  // for the asynchronous header, rather than accepting an empty locator array.
  let releaseList!: () => void;
  const listReady = new Promise<void>(resolve => { releaseList = resolve; });
  await page.route("**/api/macro-tasks?*", async route => {
    await listReady;
    await route.continue();
  });
  await page.route(`**/api/macro-tasks/${macro}/timeline?*`, async route => {
    await listReady;
    await route.continue();
  });
  await open(page, `#tasks/${macro}`);
  const facts = page.locator('[data-slot="macro-overview-facts"]');
  await expect(facts.locator(":scope > div")).toHaveCount(0);
  releaseList();
  const copy = facts.getByRole("button", { name: `复制标识 ${macro}`, exact: true });
  await expect(copy).toBeVisible();
  await expect(facts.locator(":scope > div")).toHaveCount(3);
  if (font) await facts.evaluate((element, family) => { (element as HTMLElement).style.fontFamily = family; }, font);
  const geometry = () => facts.locator(":scope > div, dt, dd, button, [data-slot=copyable-identifier] > span, svg").evaluateAll(elements => elements.map(element => element.getBoundingClientRect().toJSON()));
  const before = await geometry();
  await page.screenshot({ path: testInfo.outputPath("copy.png") });
  await copy.click();
  await expect(copy.locator(".lucide-check")).toBeVisible();
  expect(await geometry()).toEqual(before);
  await expect(copy.locator(".lucide-copy")).toBeVisible();
  expect(await geometry()).toEqual(before);
  expect(await copy.innerText()).toContain("macro-");
});


test("captures the shared Streamdown typography in a Chinese dark session", async ({ page }) => {
  await page.setViewportSize({ width: 1280, height: 850 });
  await page.emulateMedia({ reducedMotion: "reduce" });
  await page.addInitScript(() => {
    localStorage.setItem("hey-my-buddy.console.theme", "dark");
    localStorage.setItem("hey-my-buddy.language", "zh");
  });
  await open(page, "#tasks/macro-22222222-2222-4222-8222-222222222222/preview-run-b1/5?tab=session");
  const answer = page.locator('[data-session-row="answer"]').filter({ hasText: "路径编码一致" });
  await expect(answer).toBeVisible();
  const heading = answer.getByRole("heading", { name: "核对结果" });
  await expect(heading).toHaveCSS("font-size", "24px");
  await expect(answer.locator("ul")).toHaveCSS("list-style-position", "inside");
  await answer.scrollIntoViewIfNeeded();
  await mkdir(captures, { recursive: true });
  await page.screenshot({ path: `${captures}/zh-dark-1280-session-markdown.png` });
  const facts = await answer.evaluate(element => ({
    heading: { size: getComputedStyle(element.querySelector("h2")!).fontSize, lineHeight: getComputedStyle(element.querySelector("h2")!).lineHeight },
    list: { position: getComputedStyle(element.querySelector("ul")!).listStylePosition, type: getComputedStyle(element.querySelector("ul")!).listStyleType },
    itemPadding: getComputedStyle(element.querySelector("li")!).paddingTop,
    breaks: element.querySelectorAll("br").length,
  }));
  await writeFile(`${captures}/session-markdown-typography.json`, JSON.stringify(facts, null, 2) + "\n");
});
