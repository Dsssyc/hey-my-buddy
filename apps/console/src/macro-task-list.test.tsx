import { TooltipProvider } from "./components/ui/tooltip";
import type { ReactElement } from "react";
import { cleanup, fireEvent, render as baseRender, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, describe, expect, it, vi } from "vitest";
import { MacroTaskList } from "./MacroTaskList";
import { emptyMacroTaskTimelineFixture, listSummary, listFixture, macroTaskGroups } from "./macro-task-fixtures";
import type { MacroTaskListProps } from "./MacroTaskList";
import type { MacroTaskSummary } from "./macro-task-types";
import i18n from "i18next";

const props = (): MacroTaskListProps => ({
  sortFor: () => "activity-desc", onSortChange: vi.fn(),
  groups: macroTaskGroups(listFixture()), totals: { all: 12, active: 2, host: 1, review: 3 }, loading: false, error: "", reorder: null,
  filter: "all", query: "", selected: null,
  onCollapse: vi.fn(), onFilterChange: vi.fn(), onQueryChange: vi.fn(), onSelect: vi.fn(), onMore: vi.fn(), onApplyReorder: vi.fn(),
});
afterEach(() => { cleanup(); vi.restoreAllMocks(); });
const render = (ui: ReactElement) => baseRender(ui, { wrapper: TooltipProvider });
const row = (p: MacroTaskListProps, id = "macro-1") => p.groups.flatMap(group => group.macroTasks).find(item => item.macroTaskId === id)!;

describe("macro task list", () => {
  it("retains entry DOM across loading changes and uses the latest selection action", () => {
    const p = props();
    const view = render(<MacroTaskList {...p}/>);
    const entry = document.querySelector('[data-slot="macro-entry"]');
    const select = vi.fn();
    view.rerender(<MacroTaskList {...p} loading onSelect={select}/>);
    expect(document.querySelector('[data-slot="macro-entry"]')).toBe(entry);
    fireEvent.click(document.querySelector('[data-slot="macro-entry"]')!);
    expect(select).toHaveBeenCalledWith("macro-1");
  });

  it("shows standalone micro tasks inside their expanded projects with an entry mark", async () => {
    const p = props();
    p.groups[0] = { ...p.groups[0]!, total: 17 };
    render(<MacroTaskList {...p}/>);
    const headings = [...document.querySelectorAll<HTMLButtonElement>('[data-slot="macro-group-heading"]')];
    expect(headings.map(heading => heading.textContent)).toEqual(["hey-my-buddy17", "dsh-harness1"]);
    expect(headings.map(heading => heading.getAttribute("aria-expanded"))).toEqual(["true", "true"]);
    expect(headings[0]?.querySelector("svg")).toBeTruthy();
    const standalone = document.querySelector('[data-group-id="project:p1"] [data-macro-task-id="run:3f0e"]');
    expect(standalone?.getAttribute("data-kind")).toBe("standalone");
    expect(standalone?.querySelector('[data-slot="macro-entry-title"] [data-slot="standalone-mark"]')?.getAttribute("aria-hidden")).toBe("true");
    expect(document.querySelector('[data-kind="macro-task"] [data-slot="standalone-mark"]')).toBeNull();
    await userEvent.click(screen.getByRole("button", { name: "全部折叠" }));
    expect(document.querySelectorAll("[data-macro-task-id]")).toHaveLength(0);
    await userEvent.click(headings[0]!);
    expect(headings[0]?.getAttribute("aria-expanded")).toBe("true");
    expect(document.querySelector('[data-macro-task-id="run:3f0e"]')).toBeTruthy();
  });

  it("routes a project sort choice to that project's id", async () => {
    const p = props(); render(<MacroTaskList {...p}/>);
    const group = document.querySelector<HTMLElement>('[data-slot="macro-group"]')!;
    group.querySelector<HTMLButtonElement>('[data-slot="macro-sort-button"]')!.focus();
    await userEvent.keyboard("{Enter}");
    await userEvent.click(screen.getByRole("menuitemradio", { name: "创建时间" }));
    expect(p.onSortChange).toHaveBeenCalledWith(p.groups[0]!.id, "created-desc");
  });

  it("filters, searches, selects and names the tabs with their counts", async () => {
    const p = props(); render(<MacroTaskList {...p}/>);
    expect(screen.getByRole("heading", { name: "宏任务 12" }).querySelector("[data-slot=macro-list-total]")?.textContent).toBe("12");
    for (const name of ["进行中 2", "等待 Host 1", "等待验收 3"]) expect(screen.getByRole("tab", { name })).toBeTruthy();
    await userEvent.click(screen.getByRole("tab", { name: "等待 Host 1" }));
    expect(p.onFilterChange).toHaveBeenCalledWith("host");
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "原文" } });
    expect(p.onQueryChange).toHaveBeenCalledWith("原文");
    const entry = screen.getByRole("button", { name: /宏任务时间轴：设计、接口与实现/ });
    expect(entry.querySelector("time")).toBeNull();
    expect(entry.getAttribute("aria-description")).toBeNull();
    await userEvent.click(entry);
    expect(p.onSelect).toHaveBeenCalledWith("macro-1");
  });

  it("translates tab names while keeping their full accessible names", async () => {
    await i18n.changeLanguage("en");
    try {
      render(<MacroTaskList {...props()}/>);
      expect(screen.getByRole("heading", { name: "Macro tasks 12" })).toBeTruthy();
      expect(screen.getByRole("tab", { name: "Waiting for Host 1" }).textContent).toBe("Host1");
      expect(screen.getByRole("tab", { name: "Awaiting acceptance 3" }).textContent).toBe("Acceptance3");
    } finally { await i18n.changeLanguage("zh"); }
  });

  it("draws one priority state mark per entry, never an edge or count strip", () => {
    const p = props();
    const variants = [
      { host: 1, review: 2, active: 1, failed: 1, accepted: 0 },
      { host: 0, review: 1, active: 1, failed: 1, accepted: 0 },
      { host: 0, review: 0, active: 1, failed: 1, accepted: 0 },
      { host: 0, review: 0, active: 0, failed: 1, accepted: 0 },
      { host: 0, review: 0, active: 0, failed: 0, accepted: 1 },
    ];
    const rows: MacroTaskSummary[] = variants.map((counts, index) => ({ ...row(p), macroTaskId: `macro-${index}`, title: `标题 ${index}`,
      counts: { ...row(p).counts, roots: 1, ended: counts.active ? 0 : 1, ...counts } }));
    p.groups = macroTaskGroups(rows);
    render(<MacroTaskList {...p}/>);
    const entries = [...document.querySelectorAll<HTMLButtonElement>('[data-slot="macro-entry"]')];
    expect(entries.map(entry => entry.querySelector('[data-slot="state-mark"]')?.getAttribute("data-kind") ?? null)).toEqual(["hand", "review", "live", "fail", null]);
    expect(entries.every(entry => ![...entry.classList].some(name => name.startsWith("before:")))).toBe(true);
    expect(entries.every(entry => !entry.querySelector('[data-slot="macro-entry-counts"]'))).toBe(true);
    expect(entries.every(entry => entry.querySelector("time") === null)).toBe(true);
    expect(entries.every(entry => Boolean(entry.querySelector('[data-slot="macro-entry-title"] [data-slot="scrolling-title"]')))).toBe(true);
    expect(within(entries[0]!).getByText("等待 Host", { selector: ".sr-only" })).toBeTruthy();
    expect(within(entries[1]!).getByText("等待验收", { selector: ".sr-only" })).toBeTruthy();
  });

  it("uses the pause mark over member states and animates only while stopping", () => {
    const p = props();
    const base = row(p);
    p.groups = macroTaskGroups([
      { ...base, macroTaskId: "pausing", paused: { pausedAt: base.createdAt!, shutdownConfirmed: false } },
      { ...base, macroTaskId: "paused", paused: { pausedAt: base.createdAt!, shutdownConfirmed: true } },
    ]);
    render(<MacroTaskList {...p}/>);
    for (const [id, label, breathing] of [["pausing", "暂停中", true], ["paused", "已暂停", false]] as const) {
      const entry = document.querySelector(`[data-macro-task-id="${id}"] [data-slot="macro-entry"]`)!;
      const mark = entry.querySelector('[data-slot="state-mark"]')!;
      expect(mark.getAttribute("data-kind")).toBe("paused");
      expect(mark.classList.contains("state-breathe")).toBe(breathing);
      expect(within(entry as HTMLElement).getByText(label, { selector: ".sr-only" })).toBeTruthy();
      expect(entry.querySelector('[data-slot="macro-pause-state"]')).toBeNull();
    }
  });

  it("marks the selected row and keeps the full title without a hover description", () => {
    const p = props();
    const view = render(<MacroTaskList {...p}/>);
    const entry = screen.getByRole("button", { name: /宏任务时间轴：设计、接口与实现/ });
    expect(entry.getAttribute("aria-description")).toBeNull();
    view.rerender(<MacroTaskList {...p} sortFor={() => "created-desc"} selected="macro-1"/>);
    const sorted = screen.getByRole("button", { name: /宏任务时间轴：设计、接口与实现/ });
    expect(sorted.getAttribute("aria-description")).toBeNull();
    expect(sorted.getAttribute("aria-pressed")).toBe("true");
    expect(sorted.classList.contains("bg-selection")).toBe(true);
  });

  it("handles unnamed and nullable standalone facts", () => {
    const p = props();
    p.groups = macroTaskGroups([{ ...row(p), kind: "standalone", titleSource: "none", title: null, project: null, createdAt: null, lastActivityAt: null }]);
    render(<MacroTaskList {...p}/>);
    expect(screen.getByRole("button", { name: "未命名1" }).getAttribute("aria-expanded")).toBe("true");
    expect(screen.getAllByText("未命名")).toHaveLength(2);
    expect(document.querySelector('[data-slot="macro-entry"]')?.getAttribute("aria-description")).toBeNull();
  });

  it("shows empty and unmatched states and retains groups after read failure", () => {
    const p = props(); const view = render(<MacroTaskList {...p} groups={[]} totals={{all:0, active:0, host:0, review:0}}/>);
    expect(screen.getByText("没有宏任务")).toBeTruthy();
    view.rerender(<MacroTaskList {...p} groups={[]} query="找不到"/>);
    expect(screen.getByText("没有匹配的宏任务")).toBeTruthy();
    view.rerender(<MacroTaskList {...p} error="offline"/>);
    expect(screen.getByRole("button", { name: /宏任务时间轴：设计、接口与实现/ })).toBeTruthy();
  });

  it("pages only the selected group and disables all group pagination while loading", async () => {
    const p = props();
    p.groups = macroTaskGroups(listFixture(), "older");
    const view = render(<MacroTaskList {...p}/>);
    const buttons = [...document.querySelectorAll<HTMLButtonElement>('[data-slot="macro-group-more"]')];
    expect(buttons).toHaveLength(2);
    await userEvent.click(buttons[1]!);
    expect(p.onMore).toHaveBeenCalledWith("project:p2");
    view.rerender(<MacroTaskList {...p} loading/>);
    expect(buttons.every(button => button.disabled)).toBe(true);
    await userEvent.click(screen.getByRole("button", { name: "收起宏任务列表" }));
    expect(p.onCollapse).toHaveBeenCalledTimes(1);
  });

  it("reveals each appended response as one batch and resets after sorting or filtering", async () => {
    const p = props();
    const template = row(p);
    const rows = Array.from({ length: 24 }, (_, index) => ({ ...template, macroTaskId: `batch-${index}`, title: `标题 ${index}` }));
    p.groups = [{ ...p.groups[0]!, macroTasks: rows.slice(0, 7), total: 24, nextCursor: "older" }];
    const view = render(<MacroTaskList {...p}/>);
    expect(document.querySelectorAll('[data-slot="macro-entry"]')).toHaveLength(7);
    p.groups = [{ ...p.groups[0]!, macroTasks: rows.slice(0, 10) }];
    view.rerender(<MacroTaskList {...p}/>);
    await waitFor(() => expect(document.querySelectorAll('[data-slot="macro-entry"]')).toHaveLength(10));
    p.groups = [{ ...p.groups[0]!, macroTasks: rows }];
    view.rerender(<MacroTaskList {...p}/>);
    await waitFor(() => expect(document.querySelectorAll('[data-slot="macro-entry"]')).toHaveLength(24));
    view.rerender(<MacroTaskList {...p} sortFor={() => "created-desc"}/>);
    expect(document.querySelectorAll('[data-slot="macro-entry"]')).toHaveLength(24);
    view.rerender(<MacroTaskList {...p} sortFor={() => "created-desc"} filter="active"/>);
    expect(document.querySelectorAll('[data-slot="macro-entry"]')).toHaveLength(24);
  });

  it("defers a reorder under the pointer or scrolling, then applies it once", () => {
    const p = props(); const view = render(<MacroTaskList {...p}/>);
    const region = screen.getByRole("region", { name: "宏任务列表" });
    fireEvent.pointerEnter(region);
    view.rerender(<MacroTaskList {...p} reorder={{count:1}}/>);
    expect(p.onApplyReorder).not.toHaveBeenCalled();
    fireEvent.click(screen.getByRole("button", {name:"有新的活动，更新排序"}));
    fireEvent.pointerLeave(region);
    expect(p.onApplyReorder).toHaveBeenCalledTimes(1);
  });
});


it("keeps empty macro tasks selectable without an ended or execution mark", async () => {
  const empty = listSummary(emptyMacroTaskTimelineFixture().macroTask);
  const p = { ...props(), groups: macroTaskGroups([empty]), totals: { all: 1, active: 0, host: 0, review: 0 } };
  render(<MacroTaskList {...p}/>);
  const entry = document.querySelector('[data-slot="macro-entry"]')!;
  expect(entry.querySelector('[data-slot="state-mark"]')).toBeNull();
  expect(entry.textContent).toBe("梳理归档");
  await userEvent.click(entry);
  expect(p.onSelect).toHaveBeenCalledWith(empty.macroTaskId);
});
