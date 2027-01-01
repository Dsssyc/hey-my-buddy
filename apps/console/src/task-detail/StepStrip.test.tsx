import { cleanup, fireEvent, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { at, event, row, timeline } from "./task-detail.fixtures";
import { open, pane, ready, strip, stripSlice, timelineToggle } from "./task-detail.testing";

afterEach(() => { cleanup(); vi.unstubAllGlobals(); });

/** jsdom ships no matchMedia: without reduced motion the zoom waits for frames that never come. */
beforeEach(() => vi.stubGlobal("matchMedia", () => ({ matches: true })));

const scroll = () => document.querySelector<HTMLElement>('[data-slot=detail-strip-scroll]')!;
const trackSvg = () => document.querySelector<SVGElement>('[data-slot=detail-strip] [data-slot=timeline-track]')!;

describe("the step strip along the top of a micro task's detail", () => {
  it.each([["overview", "概述"], ["session", "会话"]] as const)("starts folded on %s", async (tab, label) => {
    open({ step: 3, tab });
    await ready();
    expect(screen.getByRole("tab", { name: label }).getAttribute("aria-selected")).toBe("true");
    const toggle = timelineToggle();
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    expect(toggle.querySelector('[data-slot="timeline-thumbnail"]')).toBeTruthy();
    expect(toggle.querySelector('[data-slot="thumbnail-selection"]')).toBeTruthy();
    expect(document.getElementById(toggle.getAttribute("aria-controls")!)!.hasAttribute("inert")).toBe(true);
  });

  it("keeps the reader's expansion choice across step and tab changes", async () => {
    const f = open({ step: 2, tab: "session" });
    await ready();
    const toggle = timelineToggle();
    const timeline = document.getElementById(toggle.getAttribute("aria-controls")!)!;
    const previous = screen.getByRole("button", { name: "上一步" });
    const next = screen.getByRole("button", { name: "下一步" });

    await f.user.click(previous);
    expect(screen.queryByRole("tab", { name: "会话" })).toBeNull();
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    await f.user.click(next);
    await f.user.click(screen.getByRole("tab", { name: "会话" }));
    expect(toggle.querySelector('[data-slot="timeline-thumbnail"]')).toBeTruthy();

    await f.user.click(toggle);
    expect(toggle.textContent).toContain("收起时间轴");
    expect(toggle.getAttribute("aria-expanded")).toBe("true");
    expect(timeline.hasAttribute("inert")).toBe(false);
    await f.user.click(previous);
    expect(screen.queryByRole("tab", { name: "会话" })).toBeNull();
    expect(toggle.getAttribute("aria-expanded")).toBe("true");
    await f.user.click(next);
    await f.user.click(screen.getByRole("tab", { name: "会话" }));
    expect(toggle.getAttribute("aria-expanded")).toBe("true");

    await f.user.click(toggle);
    await f.user.click(screen.getByRole("tab", { name: "概述" }));
    expect(toggle.getAttribute("aria-expanded")).toBe("false");
    expect(toggle.querySelector('[data-slot="timeline-thumbnail"]')).toBeTruthy();
    expect(timeline.hasAttribute("inert")).toBe(true);
  });

  it("centres the step the detail opened with once; a later read never recentres it", async () => {
    const f = open({ origin: "span:e2" });
    await ready();
    fireEvent.click(timelineToggle());
    const centred = scroll().scrollLeft;
    expect(centred).toBeGreaterThan(0);
    f.reread({ origin: "span:e2", timeline: timeline() });
    await ready();
    expect(scroll().scrollLeft).toBe(centred);
  });

  it("fits the whole micro task however far it is zoomed in, and takes the same zoom keys as the macro task", async () => {
    const f = open({ origin: "span:r1" });
    await ready();
    const fitted = Number(trackSvg().getAttribute("width"));
    fireEvent.keyDown(timelineToggle(), { key: "+" });
    expect(Number(trackSvg().getAttribute("width"))).toBe(fitted);
    await f.user.click(timelineToggle());
    const ruler = strip().querySelector<HTMLElement>('[data-slot="zoom-ruler"]')!;
    fireEvent.wheel(ruler, { deltaY: -300, clientX: 220 });
    expect(Number(trackSvg().getAttribute("width"))).toBeGreaterThan(fitted);
    await f.user.click(strip().querySelector<HTMLButtonElement>('[data-slot="zoom-fit"]')!);
    expect(Number(trackSvg().getAttribute("width"))).toBe(fitted);
    fireEvent.keyDown(strip(), { key: "+" });
    expect(Number(trackSvg().getAttribute("width"))).toBeGreaterThan(fitted);
    fireEvent.keyDown(strip(), { key: "-" });
    expect(Number(trackSvg().getAttribute("width"))).toBe(fitted);
    fireEvent.keyDown(strip(), { key: "+" });
    fireEvent.keyDown(strip(), { key: "0" });
    expect(Number(trackSvg().getAttribute("width"))).toBe(fitted);
  });

  it("keeps one selected slice, switches the step below with one click, and offers the delegation as its own slice", async () => {
    const f = open({ timeline: timeline(), step: 2 });
    await ready();
    fireEvent.click(timelineToggle());
    expect(stripSlice("span:r1")!.getAttribute("aria-pressed")).toBe("true");
    fireEvent.click(stripSlice("span:h1")!);
    await Promise.resolve();
    expect(pane().textContent).toContain("核对样例目录后继续");
    // The wait is focused within the step that ends it.
    expect(stripSlice("cluster:event:2")!.getAttribute("aria-pressed")).toBe("false");
    expect(stripSlice("span:h1")!.getAttribute("aria-pressed")).toBe("true");
    expect(stripSlice("span:r1")!.getAttribute("aria-pressed")).toBe("false");
    const delegation = strip().querySelector('[data-key="delegation"]')!;
    expect(delegation.getAttribute("aria-pressed")).toBe("false");
    // Keyboard-focusable overlay marks keep a clear focus outline on their hit rect.
    expect(delegation.getAttribute("class")).toContain("focus-visible:[&_.hit]:stroke-ring");
    fireEvent.click(delegation as unknown as Element);
    expect(pane().textContent).toContain("实现微任务详情");
    expect(strip().querySelector('[data-key="delegation"]')!.getAttribute("aria-pressed")).toBe("true");
  });

  it("moves one step at a time from the leading controls and disables the endpoint controls", async () => {
    const f = open({ step: 1 });
    await ready();
    const previous = () => strip().querySelector<HTMLButtonElement>('[aria-label="上一步"]')!;
    const next = () => strip().querySelector<HTMLButtonElement>('[aria-label="下一步"]')!;
    const counter = () => strip().querySelector<HTMLElement>('[data-slot="step-counter"]')!;
    const total = counter().textContent!.match(/^步骤 1 \/ (\d+)$/)?.[1];
    expect(Number(total)).toBeGreaterThan(1);
    expect(counter().className).toContain("tabular-nums");
    expect(previous().getAttribute("data-variant")).toBe("ghost");
    expect(next().getAttribute("data-variant")).toBe("ghost");
    expect(previous().getAttribute("data-size")).toBe("icon-sm");
    expect(previous().getAttribute("aria-disabled")).toBe("true");
    expect(next().hasAttribute("aria-disabled")).toBe(false);
    await f.user.click(previous());
    previous().focus(); await f.user.keyboard("{Enter} ");
    expect(counter().textContent).toBe(`步骤 1 / ${total}`);
    await f.user.click(next());
    expect(pane().textContent).toContain("路由");
    expect(counter().textContent).toBe(`步骤 2 / ${total}`);
    expect(previous().hasAttribute("aria-disabled")).toBe(false);
    await f.user.click(previous());
    expect(pane().textContent).toContain("实现微任务详情");
    expect(previous().getAttribute("aria-disabled")).toBe("true");
    fireEvent.click(timelineToggle());
    fireEvent.click(strip().querySelector('[data-key="settle:m1"]')!);
    expect(next().getAttribute("aria-disabled")).toBe("true");
    await f.user.click(next());
    expect(next().getAttribute("aria-disabled")).toBe("true");
  });

  it("offers a delivered micro task's open acceptance as its own slice at the end of the record", async () => {
    open({ timeline: timeline(), origin: "span:e2" });
    await ready();
    fireEvent.click(timelineToggle());
    const acceptance = strip().querySelector('[data-key="settle:m1"]')!;
    expect(acceptance.getAttribute("aria-pressed")).toBe("false");
    expect(acceptance.getAttribute("aria-label")).toContain("等待验收");
    expect(acceptance.querySelector('[data-slot="waiting-diamond"]')?.getAttribute("data-kind")).toBe("review");
    expect(acceptance.querySelector('[data-slot="waiting-diamond"]')?.getAttribute("fill")).toBe("none");
    fireEvent.click(acceptance);
    expect(acceptance.getAttribute("aria-pressed")).toBe("true");
    expect(pane().textContent).toContain("等待验收");
    expect(strip().querySelectorAll('[data-slot="selected-item"]')).toHaveLength(1);
  });

  it("decides the opening position once even when the first step is the open acceptance with no instant of its own", async () => {
    const f = open({ origin: "settle:m1" });
    await ready();
    expect(strip().querySelector('[data-key="settle:m1"]')!.getAttribute("aria-pressed")).toBe("true");
    // The wait's recorded start anchors the one centre-on-open; the reader's own scrolling then stands.
    fireEvent.click(timelineToggle());
    const centred = scroll().scrollLeft;
    expect(centred).toBeGreaterThan(0);
    scroll().scrollLeft = 0;
    // A later read that extends the open record does not move the reader either.
    const live = timeline();
    Object.assign(live.spans.find(span => span.spanId === "e2")!, { endAt: null, state: "executing", shutdownConfirmed: false });
    live.observedAt = "2026-09-26T12:30:00Z";
    f.reread({ timeline: live, origin: "settle:m1" });
    await ready();
    expect(scroll().scrollLeft).toBe(0);
  });

  it("selects a settled acceptance on its settling mark, reachable by mouse and alone", async () => {
    const settled = timeline();
    settled.events.push(event(4, "integrate", at("11:03")), event(5, "accept", at("11:05")));
    settled.rows = [row({ state: "accepted", acceptedAt: at("11:05") })];
    open({ timeline: settled, step: 8 });
    await ready();
    expect(pane().textContent).toContain("已验收");
    fireEvent.click(timelineToggle());
    const accept = stripSlice("event:5")!;
    expect(accept.getAttribute("aria-pressed")).toBe("true");
    expect(strip().querySelectorAll('[aria-pressed=true]')).toHaveLength(1);
    // Clicking the mark keeps the acceptance selected; the delegation stays a slice of its own.
    fireEvent.click(accept);
    expect(pane().textContent).toContain("验收");
    expect(stripSlice("event:5")!.getAttribute("aria-pressed")).toBe("true");
    fireEvent.click(strip().querySelector('[data-key="delegation"]')!);
    expect(stripSlice("event:5")!.getAttribute("aria-pressed")).toBe("false");
    expect(strip().querySelectorAll('[aria-pressed=true]')).toHaveLength(1);
  });

  it("gives a change of buddy its own slice on the boundary it happened on, selectable and alone", async () => {
    const f = open({ timeline: timeline(), step: 7 });
    await ready();
    fireEvent.click(timelineToggle());
    const handoff = strip().querySelector('[data-key^="handoff:"]')!;
    expect(handoff.getAttribute("aria-label")).toContain("换手");
    expect(handoff.getAttribute("aria-label")).toContain("gpt-6.1-sol");
    expect(handoff.getAttribute("aria-label")).toContain("claude-opus-5-5");
    fireEvent.click(handoff);
    await Promise.resolve();
    expect(pane().textContent).toContain("换手");
    expect(pane().textContent).toContain("gpt-6.1-sol");
    expect(pane().textContent).toContain("claude-opus-5-5");
    expect(strip().querySelector('[data-key^="handoff:"]')!.getAttribute("aria-pressed")).toBe("true");
    expect(strip().querySelectorAll('[aria-pressed=true]')).toHaveLength(1);
    // The turn the new buddy takes stays its own slice beside the boundary.
    fireEvent.click(stripSlice("span:e2")!);
    expect(pane().textContent).toContain("第二轮");
    expect(strip().querySelectorAll('[aria-pressed=true]')).toHaveLength(1);
  });
});
