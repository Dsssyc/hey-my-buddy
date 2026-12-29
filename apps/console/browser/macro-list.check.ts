import { mkdir, writeFile } from "node:fs/promises";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { expect } from "@playwright/test";
import type { Locator, Page } from "@playwright/test";
import { screenshots as shots, expectNoSidewaysScroll, open, settle, test } from "./preview";

const A = "macro-11111111-1111-4111-8111-111111111111";
const B = "macro-22222222-2222-4222-8222-222222222222";
const captures = fileURLToPath(new URL("../../../tmp/filter-row", import.meta.url));
const groupCaptures = fileURLToPath(new URL("../../../tmp/macro-list-groups", import.meta.url));

const words = [
  { locale: "zh-CN", list: "宏任务列表", macro: "宏任务", all: "全部", active: "进行中", host: "等待 Host", review: "等待验收", search: "搜索标题、项目或 ID", noMatch: "没有匹配的宏任务", empty: "暂无宏任务", offline: "连接中断", retry: "重试连接", collapse: "收起宏任务列表", expand: "展开宏任务列表", more: "更多", end: "结束", time: "时间统计", update: "有新的活动，更新排序" },
  { locale: "en-US", list: "Macro task list", macro: "Macro tasks", all: "All", active: "Running", host: "Waiting for Host", review: "Awaiting acceptance", search: "Search titles, projects or IDs", noMatch: "No matching macro tasks", empty: "No macro tasks yet", offline: "Disconnected", retry: "Reconnect", collapse: "Collapse macro task list", expand: "Expand macro task list", more: "More", end: "End", time: "Time statistics", update: "New activity; update order" },
] as const;

const countGroups = [
  { all: 105, active: 1, host: 0, review: 0 },
  { all: 123_456, active: 12, host: 12, review: 12 },
  { all: 1_234_567, active: 1234, host: 1234, review: 1234 },
] as const;

async function photograph(page: Page, name: string, locale: string, width: number, theme: string) {
  await settle(page);
  await mkdir(shots, { recursive: true });
  await page.screenshot({ path: join(shots, `actual-${name}-${locale}-${width}-${theme}.png`), animations: "disabled" });
}

async function photographMidMotion(page: Page, name: string, trigger: Locator, scope = page.locator("[data-slot=macro-workspace]")) {
  // A hover must not stand in for the state change we are checking.
  await trigger.hover();
  await settle(page);
  const capture = await scope.evaluateHandle(root => {
    const animations = new Set<Animation>();
    // Flush the changed styles and pause in the mutation microtask, before a
    // frame or the click's return trip can consume the short CSS transition.
    const observer = new MutationObserver(() => {
      for (const animation of root.getAnimations({ subtree: true })) {
        const timing = animation.effect!.getComputedTiming();
        if (!Number.isFinite(Number(timing.endTime)) || Number(timing.endTime) <= 40 ||
            animation.playState === "finished" || animations.has(animation)) continue;
        animation.pause();
        animation.currentTime = Number(timing.delay) + Number(timing.activeDuration) / 2;
        animations.add(animation);
      }
    });
    observer.observe(root, { attributes: true, childList: true, subtree: true });
    return {
      animations,
      release() {
        observer.disconnect();
        for (const animation of animations) if (animation.playState === "paused") animation.play();
      },
    };
  });
  try {
    await trigger.click();
    await expect.poll(() => capture.evaluate(state => [...state.animations].filter(animation => animation.playState === "paused").length),
      { message: `${name} starts motion on the changed control` }).toBeGreaterThan(0);
    const motion = await capture.evaluate(async state => {
      const paused = [...state.animations].filter(animation => animation.playState === "paused");
      await Promise.all(paused.map(animation => animation.ready));
      return {
        count: paused.length,
        samples: paused.flatMap(animation => {
          const effect = animation.effect as KeyframeEffect;
          const target = effect.target;
          if (!(target instanceof HTMLElement)) return [];
          const style = getComputedStyle(target, effect.pseudoElement);
          return [{ slot: target.dataset.slot ?? "", height: target.getBoundingClientRect().height,
            naturalHeight: parseFloat(style.getPropertyValue("--radix-collapsible-content-height")), opacity: Number(style.opacity),
            transform: style.transform,
            animation: animation instanceof CSSAnimation ? animation.animationName : null,
            transition: animation instanceof CSSTransition ? animation.transitionProperty : null,
            progress: effect.getComputedTiming().progress, frames: effect.getKeyframes() }];
        }),
      };
    });
    expect(motion.count, `${name} has visible motion`).toBeGreaterThan(0);
    for (const sample of motion.samples) {
      expect(sample.progress, `${name} is inside the animation`).toBeGreaterThan(0);
      expect(sample.progress, `${name} is inside the animation`).toBeLessThan(1);
    }
    if (name === "mid-row-select") {
      const sample = motion.samples.find(item => item.slot === "macro-entry" && item.transition === "background-color");
      expect(sample, "the selected row changes its background").toBeDefined();
      expect(new Set(sample!.frames.map(frame => frame.backgroundColor)).size).toBeGreaterThan(1);
    }
    if (name === "mid-tab-select") {
      const sample = motion.samples.find(item => item.slot === "tabs-trigger" && item.animation === "ink-glide");
      expect(sample, "the selected tab glides its underline").toBeDefined();
      expect(sample!.opacity).toBe(1);
      expect(sample!.transform).not.toBe("none");
      expect(new Set(sample!.frames.map(frame => frame.transform)).size).toBeGreaterThan(1);
    }
    const contentSlot = name.startsWith("mid-group-") || name.startsWith("mid-more-") ? "collapsible-content" : name.startsWith("mid-list-") ? "macro-sidebar" : null;
    if (contentSlot) {
      const sample = motion.samples.find(item => item.slot === contentSlot);
      expect(sample, `${name} animates ${contentSlot}`).toBeDefined();
      expect(sample!.height, `${name} has an intermediate height`).toBeGreaterThan(0);
      expect(Number.isFinite(sample!.naturalHeight), `${name} has a measured full height`).toBe(true);
      expect(sample!.height, `${name} has an intermediate height`).toBeLessThan(sample!.naturalHeight);
      expect(sample!.opacity, `${name} has intermediate opacity`).toBeGreaterThan(0);
      expect(sample!.opacity, `${name} has intermediate opacity`).toBeLessThan(1);
    }
    if (name.startsWith("mid-list-")) {
      const edges = await page.evaluate(() => {
        const sidebar = document.querySelector("[data-slot=macro-sidebar]")!.getBoundingClientRect();
        const detail = document.querySelector("[data-slot=macro-detail]")!.getBoundingClientRect();
        return { sidebarRight: sidebar.right, detailLeft: detail.left };
      });
      expect(edges.sidebarRight, `${name} sidebar stays within its grid column`).toBeLessThanOrEqual(edges.detailLeft + 1);
    }
    await expectNoSidewaysScroll(page);
    await mkdir(shots, { recursive: true });
    await page.screenshot({ path: join(shots, `actual-${name}-en-US-1280-light.png`), animations: "allow" });
    if (name.startsWith("mid-more-")) {
      await mkdir(groupCaptures, { recursive: true });
      await scope.screenshot({ path: join(groupCaptures, "en-US-1280-light-more-mid-motion.png"), animations: "allow" });
    }
  } finally {
    await capture.evaluate(state => state.release());
    await capture.dispose();
  }
  await settle(page);
}

async function themeBeforeLoad(page: Page, theme: string) {
  await page.addInitScript(value => localStorage.setItem("hey-my-buddy.console.theme", value), theme);
}

async function assertListGeometry(page: Page, width: number) {
  const list = page.locator("[data-slot=macro-list]");
  await expect(list).toBeVisible();
  await expectNoSidewaysScroll(page);
  const errors = await list.evaluate(node => {
    const frame = node.getBoundingClientRect();
    const offenders: string[] = [];
    for (const element of node.querySelectorAll<HTMLElement>("[data-slot=macro-list-heading], [data-slot=macro-search], [data-slot=macro-filter-tabs], [data-slot=macro-group-heading], [data-slot=macro-entry]")) {
      if (!element.getClientRects().length) continue;
      const box = element.getBoundingClientRect();
      if (box.left < frame.left - 1 || box.right > frame.right + 1) offenders.push(`${element.className}: outside list`);
      if (element.scrollWidth > element.clientWidth + 1 && element.dataset.slot !== "macro-entry") offenders.push(`${element.dataset.slot}: clipped ${element.scrollWidth}/${element.clientWidth}`);
    }
    for (const element of node.querySelectorAll<HTMLElement>("[data-slot=macro-group-heading] span, [data-slot=macro-filter-tabs] [data-slot=tabs-trigger], [data-slot=macro-filter-count], [data-slot=macro-list-total]")) {
      if (element.scrollWidth > element.clientWidth + 1) offenders.push(`${element.className}: text clipped`);
    }
    return offenders;
  });
  expect(errors).toEqual([]);
  const listBox = (await list.boundingBox())!;
  expect(listBox.width).toBeLessThanOrEqual(width);
  expect(listBox.width).toBeGreaterThan(width === 390 ? 350 : 287);
  const viewport = list.locator("[data-slot=scroll-area-viewport]");
  const scrollWidth = await viewport.evaluate(node => ({ content: node.scrollWidth, frame: node.clientWidth }));
  expect(scrollWidth.content, "macro list rows fit the scroll viewport").toBeLessThanOrEqual(scrollWidth.frame + 1);
  const search = list.locator("[data-slot=macro-search]");
  expect(await search.evaluate(node => getComputedStyle(node).fontSize)).toBe("14px");
  expect((await search.boundingBox())!.height).toBeGreaterThanOrEqual(32);
  const controls = await list.locator("[data-slot=macro-list-toolbar], [data-slot=macro-search], [data-slot=macro-filter-tabs]").evaluateAll(nodes => nodes.map(node => node.getBoundingClientRect()));
  expect(controls[0]!.bottom).toBeLessThanOrEqual(controls[1]!.top + 1);
  expect(controls[1]!.bottom).toBeLessThanOrEqual(controls[2]!.top + 1);
  const metrics = await list.evaluate(node => {
    const measure = (selector: string) => {
      const item = node.querySelector<HTMLElement>(selector)!;
      return { font: parseFloat(getComputedStyle(item).fontSize), height: item.getBoundingClientRect().height };
    };
    return { navigation: measure("[data-slot=macro-list-heading]"), search: measure("[data-slot=macro-search]"),
      tab: measure("[data-slot=tabs-trigger]"), group: measure("[data-slot=macro-group-heading]"), entry: measure("[data-slot=macro-entry]") };
  });
  expect(metrics.navigation.font).toBeGreaterThanOrEqual(14);
  expect(metrics.search.height).toBeGreaterThanOrEqual(32);
  expect(metrics.tab.height).toBeGreaterThanOrEqual(32);
  expect(metrics.group.font).toBeGreaterThanOrEqual(12);
  expect(metrics.group.font).toBe(14);
  expect(metrics.entry.font).toBe(13);
  expect(metrics.entry.height).toBe(28);
}

async function assertSelectedTabUnderline(page: Page) {
  const tab = page.locator("[data-slot=macro-filter-tabs] [role=tab][aria-selected=true]");
  const after = await tab.evaluate(node => {
    const style = getComputedStyle(node, "::after");
    return { content: style.content, opacity: Number(style.opacity), height: parseFloat(style.height), background: style.backgroundColor };
  });
  expect(after.content).not.toBe("none");
  expect(after.opacity).toBe(1);
  expect(after.height).toBeGreaterThanOrEqual(2);
  expect(after.background).not.toBe("rgba(0, 0, 0, 0)");
}

async function assertFilterRow(page: Page, w: typeof words[number], counts: typeof countGroups[number], group: number, width: number) {
  const format = (value: number) => new Intl.NumberFormat(w.locale).format(value);
  const list = page.locator("[data-slot=macro-list]");
  const heading = list.locator("[data-slot=macro-list-heading]");
  const total = list.locator("[data-slot=macro-list-total]");
  const filterRow = list.locator("[data-slot=macro-filter-tabs]");
  await expect(total).toHaveText(format(counts.all));
  await expect(heading).toHaveAccessibleName(`${w.macro} ${format(counts.all)}`);
  await expect(filterRow).toBeVisible();
  const listBox = (await list.boundingBox())!;
  for (const slot of ["macro-list-heading", "macro-search", "macro-filter-tabs"]) {
    const box = (await list.locator(`[data-slot=${slot}]`).boundingBox())!;
    expect(box.x, `${slot} starts inside the list`).toBeGreaterThanOrEqual(listBox.x - 1);
    expect(box.x + box.width, `${slot} ends inside the list`).toBeLessThanOrEqual(listBox.x + listBox.width + 1);
  }
  await expectNoSidewaysScroll(page);

  const fields = [
    { name: w.all, full: w.all, count: undefined },
    { name: w.active, full: w.active, count: counts.active },
    { name: w.host, full: w.host, count: counts.host },
    { name: w.review, full: w.review, count: counts.review },
  ] as const;
  const tabs = filterRow.getByRole("tab");
  await expect(tabs).toHaveCount(fields.length);
  for (const [index, field] of fields.entries()) {
    const tab = tabs.nth(index);
    await expect(tab).toHaveAccessibleName(field.count === undefined ? field.full : `${field.full} ${format(field.count)}`);
    if (field.count === undefined) continue;
    const count = tab.locator("[data-slot=macro-filter-count]");
    await expect(count).toHaveText(format(field.count));
    const number = await count.evaluate(node => ({ scroll: node.scrollWidth, client: node.clientWidth, wrap: getComputedStyle(node).whiteSpace }));
    expect(number.scroll, `${w.locale} ${field.name}: the count is not cut`).toBeLessThanOrEqual(number.client + 1);
    expect(number.wrap, `${w.locale} ${field.name}: the count stays on one line`).toBe("nowrap");
  }
  const totalNumber = await total.evaluate(node => ({ scroll: node.scrollWidth, client: node.clientWidth, numeric: getComputedStyle(node).fontVariantNumeric }));
  expect(totalNumber.scroll, "the heading total is not cut").toBeLessThanOrEqual(totalNumber.client + 1);
  expect(totalNumber.numeric, "the heading total uses tabular digits").toContain("tabular-nums");
  const headingBox = (await heading.boundingBox())!;
  const headingRight = headingBox.x + headingBox.width;
  const buttonLeft = await list.locator("[data-slot=macro-list-toolbar] button").evaluateAll(nodes =>
    Math.min(...nodes.filter(node => node.getClientRects().length).map(node => node.getBoundingClientRect().left)));
  expect(headingRight, "the heading and its total clear the toolbar buttons").toBeLessThanOrEqual(buttonLeft + 1);

  const metrics = await filterRow.evaluate(node => {
    const list = node.querySelector<HTMLElement>("[data-slot=tabs-list]")!;
    const tabs = [...list.querySelectorAll<HTMLElement>("[role=tab]")].map(tab => {
      const name = tab.querySelector<HTMLElement>("[data-slot=macro-filter-name]")!;
      const count = tab.querySelector<HTMLElement>("[data-slot=macro-filter-count]");
      const gap = Number.parseFloat(getComputedStyle(tab).columnGap) || 0;
      return { name: name.textContent ?? "", count: count?.scrollWidth ?? 0,
        natural: name.scrollWidth + (count ? gap + count.scrollWidth : 0),
        clipped: name.scrollWidth > name.clientWidth + 1, mask: getComputedStyle(name).maskImage };
    });
    return { frame: list.clientWidth, gap: Number.parseFloat(getComputedStyle(list).columnGap) || 0, tabs };
  });
  const required = metrics.tabs.reduce((sum, tab) => sum + tab.natural, 0) + metrics.gap * (metrics.tabs.length - 1);

  if (group < 3) for (const tab of metrics.tabs) {
    expect(tab.clipped, `${w.locale} group ${group}: ${tab.name} is not faded`).toBe(false);
    expect(tab.mask, `${w.locale} group ${group}: ${tab.name} has no fade mask`).toBe("none");
  }
  if (group === 3) {
    for (const [index, field] of fields.entries()) {
      const tab = tabs.nth(index);
      const name = metrics.tabs[index]!;
      if (name.name === field.full && !name.clipped) continue;
      await tab.locator("[data-slot=macro-filter-name]").hover();
      await page.waitForTimeout(700);
      await expect(page.getByRole("tooltip")).toHaveCount(0);
      await page.mouse.move(width - 8, 8);
      await expect(page.getByRole("tooltip")).toBeHidden();
    }
  }
  return { frame: metrics.frame, required: Math.round(required * 10) / 10,
    names: metrics.tabs.map(tab => ({ name: tab.name, natural: Math.round(tab.natural * 10) / 10, faded: tab.clipped })) };
}

async function assertHeaderGeometry(page: Page) {
  const header = page.locator("[data-slot=macro-overview-header]");
  await expect(header).toBeVisible();
  await expectNoSidewaysScroll(page);
  // The identifier's hit area extends beyond its 20px fact row; measure its text for clipping.
  const clipped = await header.evaluate(node => [...node.querySelectorAll<HTMLElement>("dt, dd:not(:has([data-slot=copyable-identifier])), button, [data-slot=copyable-identifier] > span")]
    .filter(element => !element.closest('[data-slot="macro-goal-fact"]') && element.getClientRects().length && (element.scrollWidth > element.clientWidth + 1 || element.scrollHeight > element.clientHeight + 1))
    .map(element => element.textContent?.trim().slice(0, 40)));
  expect(clipped, "macro header text is clipped").toEqual([]);
  const boxes = await header.locator(":scope > div").evaluateAll(nodes => nodes.map(node => node.getBoundingClientRect().toJSON()));
  expect(boxes).toHaveLength(2);
  expect(boxes[0]!.right <= boxes[1]!.left + 1 || boxes[0]!.bottom <= boxes[1]!.top + 1,
    "header identity and controls do not overlap").toBe(true);
  const escaped = await header.evaluate(node => {
    const frame = node.getBoundingClientRect();
    return [...node.querySelectorAll<HTMLElement>("dl dd")]
      .filter(item => { const box = item.getBoundingClientRect(); return box.left < frame.left - 1 || box.right > frame.right + 1; })
      .map(item => item.textContent?.trim());
  });
  expect(escaped, "header counts stay in the header").toEqual([]);
  const titleSize = await header.locator("h2").evaluate(node => parseFloat(getComputedStyle(node).fontSize));
  expect(titleSize).toBeGreaterThanOrEqual(18);
}

for (const w of words) for (const width of [1280, 390]) for (const theme of ["light", "dark"]) {
  test.describe(`macro list and header in ${w.locale}, ${width}px, ${theme}`, () => {
    test.use({ locale: w.locale, viewport: { width, height: width === 390 ? 844 : 800 }, reducedMotion: "reduce" });

    test("groups, filters, search, fold, menu and time statistics stay usable", async ({ page }) => {
      await themeBeforeLoad(page, theme);
      await open(page, "#tasks");
      // The Lead stop at 09:59 makes B the preview's most recent macro task.
      await expect(page).toHaveURL(new RegExp(`#tasks/${B}$`));
      const list = page.locator("[data-slot=macro-list]");
      await expect(list).toBeVisible();
      await expect(list.locator("[data-slot=macro-entry]")).toHaveCount(12);
      await expect(list.locator("[data-slot=macro-group-heading]")).toHaveCount(4);
      await expect(list.locator('[data-slot=macro-group-heading][aria-expanded="true"]')).toHaveCount(4);
      await assertListGeometry(page, width);
      await assertSelectedTabUnderline(page);
      await list.locator("[data-slot=macro-group-heading]").nth(1).click();
      await photograph(page, "list", w.locale, width, theme);
      await list.locator("[data-slot=macro-group-heading]").nth(1).click();

      for (const [key, label] of [["active", w.active], ["host", w.host], ["review", w.review], ["all", w.all]] as const) {
        const read = page.waitForResponse(response => {
          const url = new URL(response.url());
          return url.pathname === "/api/macro-tasks" && url.searchParams.get("filter") === key;
        });
        await list.getByRole("tab", { name: new RegExp(`^${label}`) }).click();
        await read;
        const selected = key === "all"
          ? list.getByRole("tab", { name: label, exact: true })
          : list.getByRole("tab", { name: new RegExp(`^${label} [1-9]`) });
        await expect(selected).toHaveAttribute("aria-selected", "true");
        await expect(list.getByRole("status")).toHaveCount(0);
        await expect(list.locator("[data-slot=macro-filter-tabs]")).toBeVisible();
        await assertSelectedTabUnderline(page);
        await photograph(page, `filter-${key}`, w.locale, width, theme);
      }
      await list.getByRole("textbox", { name: w.search }).fill("no-such-macro-task");
      await expect(list.getByText(w.noMatch)).toBeVisible();
      await photograph(page, "unmatched", w.locale, width, theme);
      await list.getByRole("textbox", { name: w.search }).fill("");
      await expect(list.locator("[data-slot=macro-entry]")).toHaveCount(12);

      await list.locator(`[data-macro-task-id="${A}"] [data-slot=macro-entry]`).click();
      await expect(page).toHaveURL(new RegExp(`#tasks/${A}$`));
      await assertHeaderGeometry(page);
      await photograph(page, "detail", w.locale, width, theme);

      const header = page.locator("[data-slot=macro-overview-header]");
      await header.getByRole("button", { name: w.time }).click();
      await expect(page.getByRole("dialog", { name: w.time })).toBeVisible();
      await photograph(page, "time", w.locale, width, theme);
      await page.keyboard.press("Escape");
      await expect(page.getByRole("dialog", { name: w.time })).toBeHidden();

      if (width === 390 && !await list.isVisible()) await header.getByRole("button", { name: new RegExp(w.macro) }).click();
      const selected = list.locator(`[data-macro-task-id="${A}"][data-selected="true"]`);
      await selected.hover();
      await selected.locator('[data-slot="macro-menu-button"]').click();
      await expect(page.getByRole("menuitem", { name: w.end })).toBeVisible();
      await photograph(page, "menu", w.locale, width, theme);
      await page.getByRole("menuitem", { name: w.end }).click();
      await expect(page.getByRole("dialog")).toBeVisible();
      await photograph(page, "end-confirm", w.locale, width, theme);
      await page.keyboard.press("Escape");
      await expect(page.getByRole("dialog")).toBeHidden();

      if (width === 1280) {
        await list.getByRole("button", { name: w.collapse }).click();
      } else {
        if (!await list.isVisible()) await header.getByRole("button", { name: new RegExp(w.macro) }).click();
        await list.getByRole("button", { name: w.collapse }).click();
      }
      await expect(list).toBeHidden();
      await expect(page.getByRole("button", { name: w.expand })).toBeVisible();
      await photograph(page, "list-collapsed", w.locale, width, theme);
      await page.getByRole("button", { name: w.expand }).click();
      await expect(list).toBeVisible();
    });

    test("shows an empty board and preserves existing rows after an interrupted read", async ({ page }) => {
      await themeBeforeLoad(page, theme);
      await page.route(/\/api\/macro-tasks(?:\?|$)/, async route => {
        const response = await route.fetch();
        const { defaults } = await response.json();
        await route.fulfill({ json: {
          defaults, groups: [], totals: { all: 0, active: 0, host: 0, review: 0 }, cursor: 21, changed: false,
        } });
      });
      await open(page, "#tasks");
      await expect(page.getByRole("heading", { name: w.empty })).toBeVisible();
      await expect(page.locator("[data-slot=macro-first-use]")).toBeVisible();
      await expect(page.locator("[data-slot=macro-search]")).toHaveCount(0);
      await photograph(page, "empty", w.locale, width, theme);
      await page.unrouteAll();
      await page.reload();
      await expect(page.locator("[data-slot=macro-entry]")).toHaveCount(12);
      await page.route(/\/api\/macro-tasks(?:\?|$)/, route => route.fulfill({ json: { malformed: true } }));
      await expect(page.getByRole("alert").filter({ hasText: w.offline })).toBeVisible({ timeout: 7000 });
      await expect(page.locator("[data-slot=macro-offline]")).toBeVisible();
      await expect(page.locator("[data-slot=macro-entry]")).toHaveCount(12);
      await expect(page.getByRole("button", { name: w.retry })).toBeVisible();
      await photograph(page, "offline", w.locale, width, theme);
    });
  });
}

for (const { locale, width, theme } of [
  { locale: "zh-CN", width: 1280, theme: "dark" },
  { locale: "zh-CN", width: 1280, theme: "light" },
  { locale: "en-US", width: 390, theme: "dark" },
] as const) test.describe(`grouped macro list ${locale} ${width}px ${theme}`, () => {
  test.use({ locale, viewport: { width, height: width === 390 ? 844 : 800 }, reducedMotion: "reduce" });
  test("shows every group first page and appends only the chosen group's next page", async ({ page }) => {
    await themeBeforeLoad(page, theme);
    await open(page, "#tasks");
    const list = page.locator("[data-slot=macro-list]");
    await expect(list.locator("[data-slot=macro-group]")).toHaveCount(4);
    const beta = list.locator('[data-group-id="project:synthetic-preview-beta"]');
    await expect(beta.locator("[data-slot=macro-group-heading]")).toHaveAttribute("aria-expanded", "true");
    await expect(beta.locator('[data-macro-task-id="run:preview-run-c1"][data-kind=standalone] [data-slot=standalone-mark]')).toBeVisible();
    const group = list.locator("[data-slot=macro-group]").filter({ has: page.locator(`[data-macro-task-id="${A}"]`) });
    await expect(group.locator("[data-slot=macro-entry]")).toHaveCount(5);
    await expect(group.locator("[data-slot=macro-group-more]")).toBeVisible();
    await expect(list.locator("[data-slot=macro-entry-counts]")).toHaveCount(0);
    await assertListGeometry(page, width);
    await mkdir(groupCaptures, { recursive: true });
    await page.screenshot({ path: join(groupCaptures, `${locale}-${width}-${theme}-initial.png`), animations: "disabled" });
    await list.screenshot({ path: join(groupCaptures, `${locale}-${width}-${theme}-initial-list.png`), animations: "disabled" });
    const read = page.waitForResponse(response => {
      const url = new URL(response.url());
      return url.pathname === "/api/macro-tasks" && url.searchParams.get("group") === "project:synthetic-preview-alpha" && url.searchParams.has("before");
    });
    await group.locator("[data-slot=macro-group-more]").click();
    const response = await read;
    expect(response.ok()).toBe(true);
    const data = await response.json();
    expect(data.groups).toHaveLength(1);
    expect(data.groups[0].macroTasks).toHaveLength(5);
    await expect(group.locator("[data-slot=macro-entry]")).toHaveCount(10);
    await expect(group.locator("[data-slot=macro-group-more]")).toHaveCount(0);
    await expect(beta.locator("[data-slot=macro-entry]")).toHaveCount(2);
    await expectNoSidewaysScroll(page);
    await settle(page);
    await page.screenshot({ path: join(groupCaptures, `${locale}-${width}-${theme}-more.png`), animations: "disabled" });
    await list.screenshot({ path: join(groupCaptures, `${locale}-${width}-${theme}-more-list.png`), animations: "disabled" });
  });
});

for (const width of [1280, 390]) for (const theme of ["dark", "light"]) {
  test.describe(`macro text clipping, ${width}px, ${theme}`, () => {
    test.use({ locale: "zh-CN", viewport: { width, height: width === 390 ? 844 : 800 }, reducedMotion: "reduce" });
    test("fades clipped project names and titles without full-text tooltips", async ({ page }) => {
      const labels = [
        { id: A, project: "c-two", title: "检查名称", clipped: false },
        { id: B, project: "c-two-research-and-development-for-multi-agent-console-project-name-that-does-not-fit", title: "检查宏任务列表中项目名称与标题被截断时的渐隐、全文提示以及完整的悬停显示", clipped: true },
      ];
      await themeBeforeLoad(page, theme);
      await page.route(/\/api\/macro-tasks(?:\?|$)/, async route => {
        const response = await route.fetch();
        const data = await response.json();
        const original = data.groups[0].macroTasks[0];
        data.groups = labels.map(({ id, project, title }, index) => {
          const location = { ...original.project, id: `project-${index}`, label: project };
          return { id: `project:${location.id}`, project: location, total: 1, nextCursor: null,
            macroTasks: [{ ...original, macroTaskId: id, project: location,
              title, titleSource: "macro-task", lastActivitySeq: 100 - index }] };
        });
        data.totals = { all: 2, active: 2, host: 2, review: 2 };
        data.changed = false;
        await route.fulfill({ response, json: data });
      });
      await open(page, "#tasks");
      const list = page.locator("[data-slot=macro-list]");
      await expect(list.locator("[data-slot=macro-entry]")).toHaveCount(2);
      for (const [index, { id, project, title, clipped }] of labels.entries()) {
        const group = list.locator("[data-slot=macro-group-heading]").nth(index);
        const entry = list.locator(`[data-macro-task-id="${id}"] [data-slot=macro-entry]`);
        for (const [button, text] of [[group, project], [entry, title]] as const) {
          const label = button.locator('[data-slot="scrolling-title"]');
          const geometry = await label.evaluate(node => ({
            clipped: node.scrollWidth > node.clientWidth, width: node.clientWidth, contentWidth: node.scrollWidth,
          }));
          expect(geometry.clipped, `${text}: ${JSON.stringify(geometry)}`).toBe(clipped);
          await expect(label).toHaveCSS("text-overflow", "clip");
          await expect(label).toHaveCSS("mask-image", clipped ? /linear-gradient.*28px/ : "none");
          await expect(button).toHaveAccessibleName(new RegExp(text.slice(0, 12)));
          await expect(button).not.toHaveAttribute("aria-description");
          await label.hover();
          await page.waitForTimeout(700);
          await expect(page.getByRole("tooltip")).toHaveCount(0);
          await page.mouse.move(width - 8, 8);
          await expect(page.getByRole("tooltip")).toBeHidden();
        }
        await expect(group).toHaveAttribute("aria-expanded", "true");
        await group.click();
        await expect(group).toHaveAttribute("aria-expanded", "false");
        await group.click();
        await expect(group).toHaveAttribute("aria-expanded", "true");
      }
      const viewport = list.locator("[data-slot=scroll-area-viewport]");
      expect(await viewport.evaluate(node => node.scrollWidth - node.clientWidth), "project names stay within the scroll viewport").toBeLessThanOrEqual(1);
      await expectNoSidewaysScroll(page);
    });
  });
}

// Any count, in either language, at either width: the filter row narrows its
// names instead of leaving the list, and no number loses a digit.
for (const w of words) for (const width of [1280, 390]) {
  test.describe(`filter row counts in ${w.locale}, ${width}px`, () => {
    test.use({ locale: w.locale, viewport: { width, height: width === 390 ? 844 : 800 }, reducedMotion: "reduce" });
    test("keeps the heading total and every tab count whole as the total grows", async ({ page }) => {
      await themeBeforeLoad(page, "light");
      const measured: unknown[] = [];
      let current: typeof countGroups[number] = countGroups[0];
      await page.route(/\/api\/macro-tasks(?:\?|$)/, async route => {
        const response = await route.fetch();
        const data = await response.json();
        data.totals = { ...current };
        await route.fulfill({ response, json: data });
      });
      for (const [index, counts] of countGroups.entries()) {
        current = counts;
        if (index) {
          // A full reload starts the list from the root again, so a narrow
          // window still shows the list after the first group's auto-selection.
          await page.evaluate(() => history.replaceState(null, "", "#tasks"));
          await page.reload();
          await page.getByRole("navigation").first().waitFor();
        } else await open(page, "#tasks");
        await settle(page);
        measured.push({ group: index + 1, total: counts.all, ...await assertFilterRow(page, w, counts, index + 1, width) });
        if (width === 1280 && (index === 0 || index === 2)) {
          await mkdir(captures, { recursive: true });
          await page.screenshot({ path: join(captures, `filter-row-${w.locale}-${counts.all}.png`), animations: "disabled" });
        }
      }
      await mkdir(captures, { recursive: true });
      await writeFile(join(captures, `measurements-${w.locale}-${width}.json`), `${JSON.stringify(measured, null, 2)}\n`);
    });
  });
}

for (const w of words) test.describe(`collapsed macro list heading in ${w.locale}`, () => {
  test.use({ locale: w.locale, viewport: { width: 1280, height: 800 }, reducedMotion: "reduce" });
  test("keeps the same total beside the heading on the detail side", async ({ page }) => {
    await page.addInitScript(() => localStorage.setItem("hey-my-buddy.console.view.macro-task-list-collapsed", "true"));
    await page.route(/\/api\/macro-tasks(?:\?|$)/, async route => {
      const response = await route.fetch();
      const data = await response.json();
      // No rows to select, so the collapsed detail side is the one that shows.
      data.groups = [];
      data.totals = { all: 123_456, active: 12, host: 12, review: 12 };
      await route.fulfill({ response, json: data });
    });
    await open(page, "#tasks");
    await expect(page.locator("[data-slot=macro-list]")).toBeHidden();
    const heading = page.locator("[data-slot=macro-list-heading]");
    await expect(heading).toBeVisible();
    const total = new Intl.NumberFormat(w.locale).format(123_456);
    await expect(heading).toHaveAccessibleName(`${w.macro} ${total}`);
    await expect(heading.locator("[data-slot=macro-list-total]")).toHaveText(total);
    await expectNoSidewaysScroll(page);
  });
});

// The former interaction probe: a poll refreshes facts in place, and the reader
// decides when a new activity order can move under the pointer or a scroll.
for (const w of words) test.describe(`stable macro task order in ${w.locale}`, () => {
  test.use({ locale: w.locale, viewport: { width: 1280, height: 800 } });
  test("defers activity under a pointer and below the top, with the selection retained", async ({ page }) => {
    let updated = 0;
    const id = (index: number) => index === 0 ? A : `macro-90000000-0000-4000-8000-${String(index).padStart(12, "0")}`;
    await page.route(/\/api\/macro-tasks(?:\?|$)/, async route => {
      const response = await route.fetch();
      const data = await response.json();
      const original = data.groups[0].macroTasks[0];
      const rows = Array.from({ length: 24 }, (_, index) => ({ ...original, macroTaskId: id(index),
        title: `Synthetic ${index}`, lastActivitySeq: updated && index === updated ? 1000 + index : 100 - index,
      })).sort((a, b) => b.lastActivitySeq - a.lastActivitySeq);
      data.groups = [{ id: `project:${original.project.id}`, project: original.project, total: rows.length,
        macroTasks: rows, nextCursor: null }];
      data.totals = { all: 24, active: 24, host: 24, review: 24 };
      data.changed = false;
      await route.fulfill({ response, json: data });
    });
    await open(page, "#tasks");
    const list = page.locator("[data-slot=macro-list]");
    const first = list.locator("[data-macro-task-id]").first();
    await expect(first).toHaveAttribute("data-macro-task-id", id(0));
    await page.mouse.move(1200, 10);
    updated = 1;
    await expect(first).toHaveAttribute("data-macro-task-id", id(1), { timeout: 7000 });
    await list.locator(`[data-macro-task-id="${A}"] [data-slot=macro-entry]`).click();
    await expect(page.locator("[data-slot=macro-overview-header]")).toBeVisible();
    await list.hover({ position: { x: 12, y: 12 } });
    updated = 2;
    const marker = list.getByRole("button", { name: w.update });
    await expect(marker).toBeVisible({ timeout: 7000 });
    await expect(first).toHaveAttribute("data-macro-task-id", id(1));
    await marker.click();
    await expect(first).toHaveAttribute("data-macro-task-id", id(2));
    await expect(list.locator(`[data-macro-task-id="${A}"] [data-slot=macro-entry]`)).toHaveAttribute("aria-pressed", "true");
    const viewport = list.locator("[data-slot=scroll-area-viewport]");
    await viewport.hover(); await page.mouse.wheel(0, 400);
    await expect.poll(() => viewport.evaluate(node => node.scrollTop)).toBeGreaterThan(0);
    updated = 3;
    await expect(marker).toBeVisible({ timeout: 7000 });
    await expect(first).toHaveAttribute("data-macro-task-id", id(2));
    await page.mouse.move(1200, 10);
    await viewport.focus(); await viewport.press("Home");
    await expect(first).toHaveAttribute("data-macro-task-id", id(3), { timeout: 7000 });
    await expect(list.locator(`[data-macro-task-id="${A}"] [data-slot=macro-entry]`)).toHaveAttribute("aria-pressed", "true");
  });
});

test.describe("macro list motion", () => {
  test.use({ locale: "en-US", viewport: { width: 1280, height: 800 }, reducedMotion: "no-preference" });
  test("captures intermediate group, whole-list, row and tab states", async ({ page }) => {
    await themeBeforeLoad(page, "light");
    await open(page, "#tasks");
    const list = page.locator("[data-slot=macro-list]");
    const group = list.locator("[data-slot=macro-group]").last();
    const heading = group.locator("[data-slot=macro-group-heading]");
    await expect(heading).toHaveAttribute("aria-expanded", "true");
    await photographMidMotion(page, "mid-group-collapse", heading, group);
    await expect(heading).toHaveAttribute("aria-expanded", "false");
    await photographMidMotion(page, "mid-group-expand", heading, group);
    await expect(heading).toHaveAttribute("aria-expanded", "true");

    const alpha = list.locator("[data-slot=macro-group]").filter({ has: page.locator(`[data-macro-task-id="${A}"]`) });
    await photographMidMotion(page, "mid-more-expand", alpha.locator("[data-slot=macro-group-more]"), alpha);
    await expect(alpha.locator("[data-slot=macro-entry]")).toHaveCount(10);

    const row = list.locator("[data-macro-task-id]").nth(1).locator("[data-slot=macro-entry]");
    await photographMidMotion(page, "mid-row-select", row, row);
    await expect(list.locator("[data-macro-task-id]").nth(1).locator("[data-slot=macro-entry]")).toHaveAttribute("aria-pressed", "true");
    const tab = list.getByRole("tab", { name: /^Running/ });
    await photographMidMotion(page, "mid-tab-select", tab, tab);
    await expect(list.getByRole("tab", { name: /^Running/ })).toHaveAttribute("aria-selected", "true");

    await photographMidMotion(page, "mid-list-collapse", list.getByRole("button", { name: "Collapse macro task list" }));
    await expect(list).toBeHidden();
    await photographMidMotion(page, "mid-list-expand", page.getByRole("button", { name: "Expand macro task list" }));
    await expect(list).toBeVisible();
  });
});

test.describe("macro list reduced motion", () => {
  test.use({ locale: "en-US", viewport: { width: 1280, height: 800 }, reducedMotion: "reduce" });
  test("settles group and list changes without long-running motion", async ({ page }) => {
    await open(page, "#tasks");
    const list = page.locator("[data-slot=macro-list]");
    const group = list.locator("[data-slot=macro-group]").last();
    const heading = group.locator("[data-slot=macro-group-heading]");
    await expect(heading).toHaveAttribute("aria-expanded", "true");
    await heading.click();
    await settle(page);
    await expect(heading).toHaveAttribute("aria-expanded", "false");
    await heading.click();
    await settle(page);
    await expect(heading).toHaveAttribute("aria-expanded", "true");
    await list.getByRole("button", { name: "Collapse macro task list" }).click();
    await settle(page);
    await expect(list).toBeHidden();
    const motions = await page.evaluate(() => document.getAnimations().filter(animation => {
      const end = animation.effect?.getComputedTiming().endTime;
      return end !== undefined && Number.isFinite(Number(end)) && Number(end) > 40 && animation.playState === "running";
    }).length);
    expect(motions).toBe(0);
    await expectNoSidewaysScroll(page);

    const header = page.locator("[data-slot=macro-overview-header]");
    await header.getByRole("button", { name: "Time statistics" }).click();
    const stats = page.getByRole("dialog", { name: "Time statistics" });
    await expect(stats).toBeVisible();
    expect(await stats.evaluate(node => getComputedStyle(node).animationName)).toBe("none");
    await page.keyboard.press("Escape");

    await page.getByRole("button", { name: "Expand macro task list" }).click();
    const actionRow = list.locator(`[data-macro-task-id="${A}"]`);
    await actionRow.hover();
    await actionRow.locator('[data-slot="macro-menu-button"]').click();
    const endAction = page.getByRole("menuitem", { name: "End" });
    await expect(endAction).toBeVisible();
    expect(await page.locator('[data-slot="macro-entry-menu"]').evaluate(node => getComputedStyle(node).animationName)).toBe("none");
    await endAction.click();
    const confirmation = page.getByRole("dialog");
    await expect(confirmation).toBeVisible();
    expect(await confirmation.evaluate(node => getComputedStyle(node).animationName)).toBe("none");
  });
});

// A compact mark carries state, while selection contributes only its wash.
for (const width of [1280, 390]) for (const theme of ["light", "dark"]) {
  test.describe(`macro state edges, ${width}px, ${theme}`, () => {
    test.use({ locale: "zh-CN", viewport: { width, height: width === 390 ? 844 : 800 }, reducedMotion: "reduce" });
    test("keeps compact state marks and accessible state names across selection", async ({ page }) => {
      await themeBeforeLoad(page, theme);
      await page.route(/\/api\/macro-tasks(?:\?|$)/, async route => {
        const response = await route.fetch();
        const data = await response.json();
        const original = data.groups[0].macroTasks[0];
        const variants = [
          { title: "等待接手", host: 1, review: 1, active: 1, failed: 0, accepted: 0, ended: 0 },
          { title: "进行中的任务", host: 0, review: 0, active: 1, failed: 0, accepted: 0, ended: 0 },
          { title: "Host 已给结论的失败", host: 0, review: 0, active: 0, failed: 1, accepted: 0, ended: 1 },
          { title: "全部验收", host: 0, review: 0, active: 0, failed: 0, accepted: 1, ended: 1 },
          { title: "等待验收", host: 0, review: 1, active: 0, failed: 0, accepted: 0, ended: 0 },
        ];
        const rows = variants.map(({ title, ...counts }, index) => ({ ...original,
          macroTaskId: index === 1 ? A : `macro-edge-${index}`, title, titleSource: "macro-task",
          state: index === 0 ? "host" : index === 1 ? "active" : index === 4 ? "review" : "ended",
          counts: { ...original.counts, roots: counts.host + counts.review + counts.active + counts.ended, ...counts },
          lastActivitySeq: 100 - index,
        }));
        data.groups = [{ id: `project:${original.project.id}`, project: original.project, total: rows.length,
          macroTasks: rows, nextCursor: null }];
        data.totals = { all: 5, host: 1, active: 2, review: 2 };
        data.changed = false;
        await route.fulfill({ response, json: data });
      });
      await page.route(/\/api\/macro-tasks\/macro-edge-3\/timeline(?:\?|$)/, async route => {
        const response = await route.fetch({ url: route.request().url().replace("macro-edge-3", A) });
        const data = await response.json();
        data.macroTask = { ...data.macroTask, macroTaskId: "macro-edge-3", title: "全部验收", state: "ended",
          counts: { ...data.macroTask.counts, roots: 1, host: 0, review: 0, active: 0, failed: 0, accepted: 1, ended: 1 } };
        await route.fulfill({ response, json: data });
      });
      // Start with a finished row selected, so its selection cannot create an edge.
      await open(page, "#tasks/macro-edge-3");
      const list = page.locator("[data-slot=macro-list]");
      if (width === 390) await page.locator("[data-slot=macro-overview-header]").getByRole("button", { name: /宏任务/ }).click();
      await expect(list).toBeVisible();
      const rows = list.locator("[data-slot=macro-entry]");
      await expect(rows).toHaveCount(5);
      for (const [index, state] of ["等待 Host", "进行中", "失败", "已验收", "等待验收"].entries()) {
        await expect(rows.nth(index)).toHaveAccessibleName(new RegExp(state));
      }
      await expect(rows.locator("[data-slot=macro-entry-counts]")).toHaveCount(0);
      for (const [index, mark] of ["hand", "live", "fail"].entries()) {
        await expect(rows.nth(index).locator("[data-slot=state-mark]")).toHaveAttribute("data-kind", mark);
      }
      await expect(rows.nth(3).locator("[data-slot=state-mark]")).toHaveCount(0);
      await expect(rows.nth(4).locator("[data-slot=state-mark]")).toHaveAttribute("data-kind", "review");
      const styles = () => rows.evaluateAll(nodes => nodes.map(node => {
        const style = getComputedStyle(node);
        return { background: style.backgroundColor, border: style.borderLeftWidth,
          height: node.getBoundingClientRect().height, font: style.fontSize };
      }));
      let measured = await styles();
      expect(measured.every(row => row.border === "0px" && row.height === 28 && row.font === "13px")).toBe(true);
      await assertListGeometry(page, width);
      await photograph(page, "edges-list", "zh-CN", width, theme);
      await rows.nth(1).click();
      if (width === 390) await page.locator("[data-slot=macro-overview-header]").getByRole("button", { name: /宏任务/ }).click();
      await settle(page);
      await expect(rows.nth(1)).toHaveAttribute("aria-pressed", "true");
      await rows.nth(1).hover(); await settle(page);
      measured = await styles();
      expect(measured[1].background).not.toBe(measured[0].background);
      await photograph(page, "edges-selected-live", "zh-CN", width, theme);
      await expectNoSidewaysScroll(page);
    });
  });
}

for (const theme of ["dark", "light"] as const) {
  test.describe(`filter tab pointer vs keyboard focus (${theme})`, () => {
    test.use({ locale: "zh-CN", colorScheme: theme, viewport: { width: 1280, height: 800 } });
    test("fresh-page mouse click shows no focus frame while keyboard navigation shows neutral focus", async ({ page }) => {
      await open(page, "#tasks");
      const tabs = page.locator("[data-slot=macro-filter-tabs] [role=tab]");
      const activeTab = tabs.nth(1);
      await expect(activeTab).toBeVisible();

      const box = (await activeTab.boundingBox())!;
      await page.mouse.click(box.x + box.width / 2, box.y + box.height / 2);
      await settle(page);
      const afterMouse = await activeTab.evaluate(node => {
        const style = getComputedStyle(node);
        return {
          active: document.activeElement === node,
          pointerFocus: node.getAttribute("data-pointer-focus"),
          outlineStyle: style.outlineStyle,
          bg: style.backgroundColor,
          hasShadowSpread: /[1-9]\d*px/.test(style.boxShadow),
        };
      });
      expect(afterMouse.active).toBe(true);
      expect(afterMouse.pointerFocus).toBe("true");
      expect(afterMouse.outlineStyle).toBe("none");
      expect(afterMouse.bg).toBe("rgba(0, 0, 0, 0)");
      expect(afterMouse.hasShadowSpread).toBe(false);

      await page.keyboard.press("ArrowRight");
      await expect(tabs.nth(2)).toBeFocused();
      await page.keyboard.press("ArrowLeft");
      await expect(activeTab).toBeFocused();
      await settle(page);
      const afterKeyboard = await activeTab.evaluate(node => {
        const style = getComputedStyle(node);
        const probe = document.createElement("div");
        probe.style.backgroundColor = "var(--selection)";
        document.body.append(probe);
        const selection = getComputedStyle(probe).backgroundColor;
        probe.remove();
        return {
          active: document.activeElement === node,
          pointerFocus: node.getAttribute("data-pointer-focus"),
          outlineStyle: style.outlineStyle,
          bg: style.backgroundColor,
          selection,
        };
      });
      expect(afterKeyboard.active).toBe(true);
      expect(afterKeyboard.pointerFocus).toBeNull();
      expect(afterKeyboard.outlineStyle).toBe("none");
      expect(afterKeyboard.bg).toBe(afterKeyboard.selection);
    });
  });
}
