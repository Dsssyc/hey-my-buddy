import { act, cleanup, fireEvent, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import i18n from "i18next";
import { afterEach, describe, expect, it, vi } from "vitest";
import { ApiError } from "../api";
import { CODEX, HOST, OPUS, at, audit, client, event, inquiry, row, routing, span, task, timeline, workflow } from "./task-detail.fixtures";
import { chosenStep, open, pane, ready, step, strip, stripSlice, timelineToggle } from "./task-detail.testing";
import type { Artifact, Integration } from "./types";

afterEach(cleanup);

describe("opening the detail of a micro task", () => {
  it("names a model overload briefly in both languages", async () => {
    try {
      for (const [language, label] of [["zh", "模型服务满载"], ["en", "Model service overloaded"]]) {
        await act(async () => { await i18n.changeLanguage(language); });
        open({ step: 7, replies: { task: task({ state: "failed", providerRejection: {
          code: "overloaded", nativeCode: "serverOverloaded" },
          selectedAttempt: { attemptId: "att-2", result: { terminationReason: "harness-error" } } }),
          workflow: workflow({ state: "failed" }) } });
        await ready();
        expect(pane().textContent).toContain(label);
        cleanup();
      }
    } finally { await act(async () => { await i18n.changeLanguage("zh"); }); }
  });

  it.each([
    ["zh", "内容策略拒绝", "提供方说明", "Original provider explanation.\nSecond line <literal>."],
    ["en", "Rejected by provider content policy", "Provider message", undefined],
  ] as const)("shows a failed content-policy turn in %s", async (language, label, section, message) => {
    await act(async () => { await i18n.changeLanguage(language); });
    try {
      const data = timeline({ rows: [row({ state: "failed", status: "failed" })] });
      Object.assign(data.spans.find(item => item.spanId === "e2")!, { state: "failed", resultStatus: "failed", error: message });
      const providerRejection = { code: "content-policy" as const, message };
      const record = workflow({ state: "failed" });
      record.turns[0] = { ...record.turns[0], state: "failed", providerRejection };
      open({ step: 7, timeline: data, replies: { workflow: record, task: task({ state: "failed",
        selectedAttempt: { attemptId: "att-2", result: { terminationReason: "harness-error" } },
        ...(message ? {} : { providerRejection }),
      }) } });
      await ready();
      expect(pane().textContent).toContain(label);
      expect(pane().textContent).not.toMatch(/已改派|rerouted/i);
      const details = within(pane()).queryByRole("group", { name: section });
      if (message) {
        expect(details?.querySelector("p")?.textContent).toBe(message);
        expect(pane().textContent?.split(message)).toHaveLength(2);
      } else expect(details).toBeNull();
    } finally {
      cleanup();
      await act(async () => { await i18n.changeLanguage("zh"); });
    }
  });

  it("offers overview and session only for routing and execution steps", async () => {
    const f = open({ step: 1 });
    await ready();
    expect(screen.queryByRole("tablist")).toBeNull();
    for (const executionStep of [2, 3]) {
      f.atStep(executionStep);
      expect(screen.getByRole("tab", { name: "概述" }).getAttribute("aria-selected")).toBe("true");
      expect(screen.getByRole("tab", { name: "会话" })).toBeTruthy();
      expect(screen.queryByRole("button", { name: "查看会话" })).toBeNull();
    }
    f.atStep(4);
    expect(screen.queryByRole("tablist")).toBeNull();
  });

  it("reads the micro task, then chooses the step: the last turn of a delivered micro task, and says so to the address", async () => {
    const f = open();
    await ready();
    expect(f.reads.task).toHaveBeenCalledWith("m1", expect.any(AbortSignal));
    expect(f.reads.workflow).toHaveBeenCalledWith("m1");
    expect(f.reads.audit).toHaveBeenCalledWith("m1", ["decision-1"]);
    expect(f.reads.inquiries).toHaveBeenCalledWith("m1");
    expect(chosenStep()).toContain("回合 2");
    // The steps sit in the strip along the top: this micro task's own timeline row.
    expect(strip()).toBeTruthy();
    expect(stripSlice("span:e2")!.getAttribute("aria-pressed")).toBe("true");
    expect(stripSlice("span:e1")!.getAttribute("aria-pressed")).toBe("false");
    expect(f.onStep).toHaveBeenCalledExactlyOnceWith(7);
  });

  it("opens on the step the address names, and replaces an address whose step does not exist", async () => {
    const named = open({ step: 3 });
    await ready();
    expect(chosenStep()).toContain("回合 1");
    expect(named.onStep).not.toHaveBeenCalled();
    cleanup();
    const gone = open({ step: 99 });
    await ready();
    expect(chosenStep()).toContain("回合 2");
    expect(gone.onStep).toHaveBeenCalledExactlyOnceWith(7);
  });

  it("opens on the step that the timeline's span or marker it came from belongs to", async () => {
    const fromRoute = open({ origin: "span:r1" });
    await ready();
    expect(chosenStep()).toContain("路由");
    cleanup();
    const fromWait = open({ origin: "span:h1" });
    await ready();
    expect(pane().textContent).toContain("需要读取样例目录");
    cleanup();
    open({ origin: "settle:m1" });
    await ready();
    expect(chosenStep()).toContain("验收");
    expect(fromRoute.onStep).toHaveBeenCalledExactlyOnceWith(2);
    expect(fromWait.onStep).toHaveBeenCalledExactlyOnceWith(4);
  });

  it("waits for the timeline before it lists the steps, and lists the delegation alone, with a note, when the timeline has no row for it", async () => {
    const waiting = open({ timeline: null, timelineLoading: true });
    expect(await screen.findByRole("status")).toBeTruthy();
    expect(screen.queryByRole("group", { name: "微任务步骤" })).toBeNull();
    expect(waiting.onStep).not.toHaveBeenCalled();
    cleanup();
    const cut = timeline();
    cut.rows = [];
    open({ timeline: cut });
    await ready();
    expect(document.querySelector("[data-slot=detail-strip]")).toBeNull();
    expect(document.querySelector("[data-slot=task-detail]")!.textContent).toContain("缺少此微任务的记录行");
    expect(pane().textContent).toContain("实现微任务详情");
  });

  it("goes back by Escape, unless the key is for a field or a dialog, and not while the page is elsewhere", async () => {
    const f = open();
    await ready();
    fireEvent.keyDown(document.body, { key: "Escape" });
    expect(f.onBack).toHaveBeenCalledTimes(1);
    const field = document.body.appendChild(document.createElement("input"));
    fireEvent.keyDown(field, { key: "Escape" });
    const dialog = document.body.appendChild(document.createElement("div"));
    dialog.setAttribute("role", "dialog");
    fireEvent.keyDown(dialog, { key: "Escape" });
    expect(f.onBack).toHaveBeenCalledTimes(1);
    field.remove();
    dialog.remove();
    cleanup();
    const away = open({ active: false });
    fireEvent.keyDown(document.body, { key: "Escape" });
    expect(away.onBack).not.toHaveBeenCalled();
  });

  it("switches detail steps with horizontal arrows, clamps both ends and focuses the step's own slice", async () => {
    const f = open({ step: 1 });
    await ready();
    await f.user.click(timelineToggle());
    await f.user.keyboard("{ArrowLeft}"); expect(chosenStep()).toContain("委派");
    await f.user.keyboard("{ArrowRight}"); expect(chosenStep()).toContain("路由");
    expect(document.activeElement?.getAttribute("data-key")).toBe("span:r1");
    await f.user.keyboard("{ArrowLeft}"); expect(chosenStep()).toContain("委派");
    for (let press = 0; press < 10; press += 1) await f.user.keyboard("{ArrowRight}");
    expect(chosenStep()).toContain("验收");
    expect(document.activeElement?.getAttribute("aria-pressed")).toBe("true");
    await f.user.keyboard("{ArrowLeft}"); expect(document.activeElement?.getAttribute("data-key")).toBe("span:e2");
    const field = document.body.appendChild(document.createElement("input")); field.focus();
    // A key for a field is not a key for the detail: the step stays where the reader left it.
    await f.user.keyboard("{ArrowLeft}"); expect(chosenStep()).toContain("回合 2"); field.remove();
  });

  it("shows a read that failed as a failure with a retry that reads again", async () => {
    const reads = client();
    (reads.task as ReturnType<typeof vi.fn>).mockRejectedValueOnce(new ApiError("NOT_FOUND", "Unknown runId"));
    const f = open({ client: reads });
    expect((await screen.findByRole("alert")).textContent).toContain("Unknown runId");
    expect(screen.getByRole("heading", { name: "读取微任务失败" })).toBeTruthy();
    expect(screen.queryByRole("group", { name: "微任务步骤" })).toBeNull();
    await f.user.click(screen.getByRole("button", { name: "重试读取" }));
    await ready();
    expect(reads.task).toHaveBeenCalledTimes(2);
  });
});

describe("the head of the detail", () => {
  it("names the micro task, its state and elapsed time in the header", async () => {
    open();
    await ready();
    const head = document.querySelector("[data-slot=detail-header]") as HTMLElement;
    expect(within(head).getByRole("heading", { name: "微任务详情" })).toBeTruthy();
    expect(head.textContent).toContain("等待验收");
    expect(within(head).queryByText("回合")).toBeNull();
    expect(within(head).queryByText("归属")).toBeNull();
    expect(head.textContent).toContain("历时");
    expect(within(head).queryByText("开始")).toBeNull();
    expect(head.querySelector("[data-slot=detail-status]")?.parentElement?.querySelector("button[aria-label=重新读取]")).toBeTruthy();
  });

  it("falls back to the first line of the task for a title without a tooltip", async () => {
    const untitled = task();
    delete (untitled.workflow as { title?: string }).title;
    open({ replies: { task: untitled } });
    await ready();
    const title = document.querySelector("[data-slot=detail-header] h2") as HTMLElement;
    expect(title.textContent).toBe("实现微任务详情，左边是步骤，右边是这一步的内容。");
    await userEvent.setup().hover(title);
    expect(screen.queryByRole("tooltip")).toBeNull();
    expect(title.hasAttribute("aria-description")).toBe(false);
  });

  it("writes a wait for a Lead's decision as a wait for the Lead, in the head and on the rail", async () => {
    const awaiting = workflow({ state: "awaiting-host", activeRequest: { requestId: "req-2", state: "open", createdAt: at("11:00"), decidedAt: null, decisionId: null,
      routing: false, summary: "要不要改范围", reason: null, attempted: null, neededWork: [], expectedArtifacts: [], acceptance: null, preparationError: null },
    counts: { turns: 2, openRequests: 1 } });
    const leadTimeline = timeline();
    leadTimeline.rows = [row({ state: "awaiting-host", rootLeadRunId: "lead-1" })];
    leadTimeline.spans = leadTimeline.spans.filter(item => item.spanId !== "e2" && item.spanId !== "q2");
    leadTimeline.spans.push(span("h2", "host", at("11:00"), null, { state: "open", requestId: "req-2" }));
    leadTimeline.events = leadTimeline.events.filter(item => item.kind === "dispatch");
    open({ timeline: leadTimeline, replies: { workflow: awaiting, task: task({ workflow: { ...task().workflow, state: "awaiting-host" }, lineage: { ...task().lineage, rootLeadRunId: "lead-1" } }) } });
    await ready();
    expect(document.querySelector("[data-slot=detail-header]")!.textContent).toContain("等待 Lead");
    expect(pane().textContent).toContain("等待 Lead");
    expect(stripSlice("span:h2")!.getAttribute("aria-pressed")).toBe("true");
    expect(pane().textContent).not.toContain("等待 Host");
  });

  it("marks a micro task that waits for acceptance, one that is running and one that failed with their own words", async () => {
    for (const [state, status, word] of [["accepted", "completed", "已验收"], ["failed", "failed", "失败"], ["executing", "running", "进行中"], ["interrupted", "interrupted", "已打断，等待 Host"], ["cancelled", "cancelled", "已取消"]] as const) {
      cleanup();
      open({ replies: { workflow: workflow({ state }), task: task({ status, workflow: { ...task().workflow, state }, activeAttemptId: null }) } });
      await ready();
      expect(document.querySelector("[data-slot=detail-header]")!.textContent, state).toContain(word);
    }
  });

  it("tells that a turn is past its expected time or silent only while it is the one running", async () => {
    const reminders = { overdue: true, possiblyStuck: true, lastNativeEventAt: null, toolInProgress: false };
    const running = task({ state: "running", activeAttemptId: "att-2", selectedAttempt: { attemptId: "att-2", reminders } });
    const live = timeline();
    Object.assign(live.spans.find(item => item.spanId === "e2")!, { endAt: null, state: "executing", shutdownConfirmed: false });
    open({ timeline: live, replies: { task: running, workflow: workflow({ state: "executing" }) } });
    await ready();
    const head = document.querySelector("[data-slot=detail-header]") as HTMLElement;
    expect(head.textContent).toContain("已超过预期");
    expect(head.textContent).toContain("疑似停滞");
    expect(pane().textContent).toContain("已超过预期");
    cleanup();
    // The same record on a micro task whose attempt is no longer running warns of nothing.
    open({ replies: { task: task({ state: "completed", activeAttemptId: null, selectedAttempt: { attemptId: "att-2", reminders } }) } });
    await ready();
    expect(document.querySelector("[data-slot=detail-header]")!.textContent).not.toContain("疑似停滞");
  });

  it("reads the micro task again by its button without a checking-time tooltip", async () => {
    const f = open();
    await ready();
    const button = screen.getByRole("button", { name: "重新读取" });
    await f.user.hover(button);
    expect(screen.queryByRole("tooltip")).toBeNull();
    expect(button.hasAttribute("aria-description")).toBe(false);
    const before = (f.reads.task as ReturnType<typeof vi.fn>).mock.calls.length;
    await f.user.click(button);
    await waitFor(() => expect((f.reads.task as ReturnType<typeof vi.fn>).mock.calls.length).toBeGreaterThan(before));
  });

  it("keeps what was read when a later read fails, says so, and reads again on retry", async () => {
    const reads = client();
    const f = open({ client: reads });
    await ready();
    (reads.workflow as ReturnType<typeof vi.fn>).mockRejectedValue(new ApiError("NETWORK", "连接中断"));
    await act(async () => { await new Promise(resolve => setTimeout(resolve, 3100)); });
    expect((await screen.findByRole("alert")).textContent).toContain("连接中断");
    expect(chosenStep()).toContain("回合 2");
    (reads.workflow as ReturnType<typeof vi.fn>).mockImplementation(async () => ({ value: workflow() }));
    await f.user.click(within(screen.getByRole("alert")).getByRole("button", { name: "重试读取" }));
    await waitFor(() => expect(screen.queryByRole("alert")).toBeNull());
  }, 10000);
});

describe("the delegation", () => {
  it("is the task, where it came from and the micro tasks around it", async () => {
    const long = "第一段。".repeat(120);
    const lead = workflow({ ownedMicroTasks: [{ runId: "h1" }], delegationAuthority: true });
    const withFixes = timeline();
    withFixes.rows = [row({ fixes: "m0", fixesTitle: "被修正的微任务", fixesTitleSource: "title", fixedBy: ["m2"] }), row({ runId: "m0", title: "被修正的微任务" }), row({ runId: "m2", title: "后来的修正" }), row({ runId: "h1", title: "核对路径" })];
    const f = open({ step: 1, timeline: withFixes, replies: { task: task({ task: long, lineage: { ...task().lineage, leadOwnership: { leadRunId: "m0", leadTurnId: "turn-0", createdAt: at("10:00") } } }), workflow: lead } });
    await ready();
    const text = pane().textContent!;
    expect(text).not.toContain("原始委派方");
    expect(text).not.toContain("当前负责方");
    expect(text).toContain("Host");
    expect(text).toContain("hey-my-buddy");
    expect(text).toContain("/work/m1");
    expect(text).toContain("带委派权");
    // Height folding keeps the complete Markdown tree; geometry is checked in the browser.
    expect(text).toContain(long);
    expect(within(pane()).queryByRole("button", { name: /复制标识 m1/ })).toBeNull();
    await f.user.click(within(pane()).getByRole("button", { name: "核对路径" }));
    expect(f.onOpenRun).toHaveBeenLastCalledWith("h1");
    expect(within(pane()).queryByRole("button", { name: "路由计算" })).toBeNull();
    await f.user.click(within(pane()).getAllByRole("button", { name: "被修正的微任务" })[0]!);
    expect(f.onOpenRun).toHaveBeenLastCalledWith("m0");
    expect(pane().textContent).toContain("被修正 1 次");
    await f.user.click(within(pane()).getByRole("button", { name: "后来的修正" }));
    expect(f.onOpenRun).toHaveBeenLastCalledWith("m2");
  });
});

describe("the route", () => {
  it("names the Router, how it was asked, what it chose and why", async () => {
    open({ step: 2 });
    await ready();
    const band = pane().querySelector("[data-slot=detail-band]") as HTMLElement;
    expect(band.textContent).toContain("Router");
    expect(band.textContent).toContain("codex / openai / gpt-6-luna / high");
    expect(band.textContent).toContain("快速");
    expect(pane().textContent).toContain("codex / openai / gpt-6.1-sol / high");
    expect(pane().textContent).toContain("近期同类微任务里它一次通过");
    // The list of candidates and their preferences is not shown.
    expect(pane().textContent).not.toMatch(/候选|偏好/);
  });

  it("says what the record lacks is unrecorded, and fills in nothing from today's facts", async () => {
    open({ step: 2, replies: { routing: [routing({ routerBuddy: null, routingMode: null, selectedBuddy: null, reason: null })] }, timeline: (() => {
      const bare = timeline();
      bare.spans.find(item => item.spanId === "r1")!.routing = null;
      return bare;
    })() });
    await ready();
    const band = pane().querySelector("[data-slot=detail-band]") as HTMLElement;
    expect(band.textContent).toContain("未记录");
    expect(pane().textContent).not.toContain("gpt-6-luna");
    expect(pane().textContent!.match(/未记录/g)!.length).toBeGreaterThanOrEqual(3);
  });

  it("says a choice by the program was not a model's, and a route that failed or abstained is not a success", async () => {
    open({ step: 2, replies: { routing: [routing({ source: "single-candidate" })] } });
    await ready();
    expect(pane().textContent).toContain("程序直选");
    expect(pane().textContent).toContain("未调用 Router");
    cleanup();
    const failed = timeline();
    Object.assign(failed.spans.find(item => item.spanId === "r1")!, { resultStatus: "failed", error: "路由边界被拒绝" });
    open({ step: 2, timeline: failed });
    await ready();
    expect(pane().textContent).toContain("失败");
    expect(pane().textContent).toContain("路由边界被拒绝");
  });

  it("lists cooled candidates and their retry times on a route with no available candidate", async () => {
    const blocked = timeline();
    blocked.spans.find(item => item.spanId === "r1")!.routing = {
      routingMode: null, selectedBuddy: null,
      reason: { code: "all-candidates-cooling", params: { retryAt: at("12:00") } }, note: null,
    };
    open({ step: 2, timeline: blocked, replies: {
      routing: [routing({ source: "no-candidate" })],
      bases: { "decision-1": { constraints: {}, requiredCapabilities: [], candidateCount: 0, excluded: [], overloadedModelServices: [], cooling: [{ buddy: CODEX, coolingUntil: at("12:00") }, { buddy: OPUS, coolingUntil: at("12:30") }], preferences: [] } },
    } });
    await ready();
    expect(pane().textContent).toContain("所有候选均在冷却中");
    await userEvent.setup().click(within(pane()).getByRole("button", { name: "提交时的约束" }));
    expect(pane().textContent).toContain("冷却中的候选 2 个");
    expect(pane().textContent).toContain(CODEX.model);
    expect(pane().textContent).toContain(OPUS.model);
  });

  it("renders every route's complete reason as Markdown; the browser checks height folding", async () => {
    const reason = "## 选择依据\n\n- 核对 `contract.ts`\n\n" + "具体的选择依据。".repeat(60);
    const two = timeline();
    two.spans.find(item => item.spanId === "r1")!.routing!.note = reason;
    two.spans.push(span("r2", "routing", at("10:40"), at("10:41"), { attemptId: "att-r2", decisionId: "decision-2", routing: { routingMode: "fast", selectedBuddy: CODEX, reason: null, note: reason + "二" } }));
    open({ step: 2, timeline: two, replies: { routing: [routing(), routing({ decisionId: "decision-2" })] } });
    await ready();
    expect(within(pane()).getByRole("heading", { name: "选择依据" })).toBeTruthy();
    expect(pane().querySelector("li code")?.textContent).toBe("contract.ts");
    expect(pane().textContent).toContain("具体的选择依据。".repeat(60));
    fireEvent.click(timelineToggle());
    fireEvent.click(stripSlice("span:r2")!);
    expect(pane().textContent).toContain("具体的选择依据。".repeat(60) + "二");
  });
});

describe("a turn", () => {
  it("opens with the task, then what happened in it, then its result and what is left, then its seal", async () => {
    const artifact: Artifact = { artifactId: "art-1", kind: "output", contentForm: "sealed-inline-v1", attemptId: "att-1", sealedEvidence: null, legacyEvidence: { manifestSha256: "f".repeat(64) }, integrationSource: { kind: "patch", baseCommit: "d286db0aa", path: "/p.patch", sha256: "a".repeat(64) }, runId: null, generation: null, resultFile: null, unsealedChanges: false, diffPath: "/diffs/1.diff",
      changedPaths: ["a.ts", "b.ts"], partial: false, verified: null, final: null, cumulativePatch: { baseCommit: "d286db0aa", path: "/p.patch", sha256: "a".repeat(64), changedPaths: ["a.ts"] } };
    const integration: Integration = { integrationId: "int-1", artifactId: "art-1", state: "not-required", strategy: "not-required", target: null, beforeCommit: null, afterCommit: null,
      verification: { version: null, mergeBaseCommit: null, expectedTree: null, differingPaths: [], conflictingPaths: [], adjustments: [], hostPaths: ["docs/console.md"], artifactMode: null, artifactOid: null, note: null }, hostPaths: ["docs/console.md"], note: "未整合", actor: HOST, createdAt: at("11:05") };
    const f = open({ step: 3, replies: { workflow: workflow({ artifacts: [artifact], integrations: [integration] }), inquiries: { items: [
      inquiry({ messageId: "q1", question: "读到哪里了？", state: "answered", answer: { text: "读到第二个文件。", at: at("10:21"), truncated: false } }),
      inquiry({ messageId: "q2", question: "收到请回复", state: "unavailable", reason: { code: "inquiry-no-live-agent", params: {} }, answer: null, createdAt: at("10:31") }),
      inquiry({ messageId: "q3", attemptId: "att-2", question: "第二轮的问询", state: "queued" }),
    ], more: false } } });
    await ready();
    const text = () => pane().textContent!;
    expect(text()).toContain("回合 1");
    expect(text()).not.toContain("实现微任务详情，左边是步骤");
    expect(text()).toContain("读到哪里了？");
    expect(text()).toContain("已答复");
    expect(text()).toContain("读到第二个文件。");
    expect(text()).toContain("问询已结束");
    expect(text()).not.toContain("第二轮的问询");
    await waitFor(() => expect(text()).toContain("第一轮：读完了旧的详情"));
    const seal = within(pane()).getByRole("button", { name: "art-1" });
    expect(seal.getAttribute("aria-expanded")).toBe("true");
    await waitFor(() => expect(text()).toContain("art-1"));
    expect(text()).toContain("f".repeat(64));
    expect(text()).not.toContain("3f9a2c1d00");
    expect(text()).toContain("/diffs/1.diff");
    expect(text()).toContain("d286db0aa");
    expect(text()).toContain("/p.patch");
    // The reason an inquiry could not be delivered is in its hint.
    await f.user.hover(within(pane()).getByText("问询已结束"));
    expect((await screen.findAllByText("没有可接收问询的活动代理。"))[0]).toBeTruthy();
  });

  it("keeps a later turn's own result without repeating continuation input", async () => {
    open({ step: 7 });
    await ready();
    expect(pane().textContent).not.toContain("继续。工作区已恢复");
    expect(pane().textContent).not.toContain("实现微任务详情，左边是步骤");
    expect(pane().textContent).toContain("第二轮：详情页已经按回合重做。");
    expect(pane().textContent).toContain("浏览器检查还要补两项");
    expect(pane().textContent).not.toContain("第一轮：读完了旧的详情");
  });

  it("writes a result that has not been read yet as loading, and a missing one as unrecorded", async () => {
    const f = open({ step: 3 });
    await ready();
    await waitFor(() => expect(pane().textContent).toContain("第一轮：读完了旧的详情"));
    expect(f.reads.audit).toHaveBeenCalled();
    cleanup();
    const slow = client();
    (slow.audit as ReturnType<typeof vi.fn>).mockImplementation(() => new Promise(() => undefined));
    open({ step: 3, client: slow });
    await ready();
    expect(pane().textContent).toContain("正在读取");
  });

  it("says from whom the buddy came: the Host's own pick, the user's lock, the only candidate, or nothing recorded", async () => {
    open({ step: 7 });
    await ready();
    expect(pane().querySelector("[data-slot=detail-band]")!.textContent).toContain("Host 指定");
    cleanup();
    open({ step: 3, replies: { routing: [routing({ source: "single-candidate" })] } });
    await ready();
    expect(pane().querySelector("[data-slot=detail-band]")!.textContent).toContain("唯一候选");
    cleanup();
    const bare = workflow();
    bare.turns = [bare.turns[0]!, { ...bare.turns[1]!, routing: null }];
    open({ step: 3, replies: { workflow: bare } });
    await ready();
    expect(pane().querySelector("[data-slot=detail-band]")!.textContent).toContain("未记录路由");
  });

  it("writes the usage of this execution alone, the cache inside the input, and what was not recorded as unknown, never as nought", async () => {
    open({ step: 3 });
    await ready();
    const band = pane().querySelector("[data-slot=detail-band]") as HTMLElement;
    expect(band.textContent).toContain("输入 23.4k");
    expect(band.textContent).toContain("输出 3.1k");
    expect(band.textContent).toContain("缓存 18.0k");
    expect(within(band).getByLabelText(/输入 23,400（含缓存 18,000）/)).toBeTruthy();
    cleanup();
    const unknown = workflow();
    unknown.turns = [{ ...unknown.turns[0]!, tokenUsage: null }, { ...unknown.turns[1]!, tokenUsage: { inputTokens: null, cachedInputTokens: null, outputTokens: 4200, source: "zcode-native", scope: "attempt" } }];
    open({ step: 3, replies: { workflow: unknown } });
    await ready();
    const partial = pane().querySelector("[data-slot=detail-band]")!.textContent!;
    expect(partial).toContain("输入 未知");
    expect(partial).toContain("输出 4.2k");
    expect(partial).not.toMatch(/输入 0\b/);
    cleanup();
    open({ step: 7, replies: { workflow: { ...unknown, currentTurn: { ...unknown.currentTurn!, tokenUsage: null } } } });
    await ready();
    expect(pane().querySelector("[data-slot=detail-band]")!.textContent).toContain("用量未记录");
  });

  it("writes the session short and copyable with whether it was resumed", async () => {
    const sessioned = task({ selectedAttempt: { attemptId: "att-2", result: { terminationReason: "completed", result: { nativeSession: {
      storageScope: "task-private", storageOwner: "hey-my-buddy-attempt", nativeAppVisibility: "not-listed-in-native-app" } } } } });
    open({ step: 7, replies: { task: sessioned } });
    await ready();
    const band = pane().querySelector("[data-slot=detail-band]") as HTMLElement;
    expect(band.textContent).toContain("恢复");
    const copy = within(band).getByRole("button", { name: /复制标识 01a2f7c4-2e31/ });
    expect(copy.textContent).toContain("…");
    expect(copy.getAttribute("aria-label")).toContain("01a2f7c4-2e31");
    cleanup();
    open({ step: 3 });
    await ready();
    expect(pane().querySelector("[data-slot=detail-band]")!.textContent).toContain("新会话");
    expect(within(pane()).getByRole("button", { name: /复制标识/ })).toBeTruthy();
  });

  it("writes why an execution did not end as it should: the cause, who cancelled it and why, a native limit", async () => {
    const stopped = task({ state: "cancelled", workflow: { ...task().workflow, state: "cancelled" }, stopInitiator: "host",
      selectedAttempt: { attemptId: "att-2", result: { terminationReason: "wrap-up" }, stopInitiator: "host" },
      cancellation: { actor: HOST, note: "改由 Host 接手" } });
    open({ step: 7, replies: { task: stopped, workflow: workflow({ state: "cancelled" }) } });
    await ready();
    expect(pane().textContent).toContain("终止原因：Host 有序收尾完成");
    expect(pane().textContent).toContain("由 Host 停止");
    expect(pane().textContent).toContain("改由 Host 接手");
    cleanup();
    const limited = task({ state: "failed", workflow: { ...task().workflow, state: "failed" }, providerRejection: { code: "quota-exceeded" }, selectedAttempt: { attemptId: "att-2", result: { terminationReason: "harness-error" } } });
    open({ step: 7, replies: { task: limited, workflow: workflow({ state: "failed" }) } });
    await ready();
    expect(pane().textContent).toContain("额度耗尽");
    cleanup();
    // A turn that ended as it should says nothing of its ending.
    open({ step: 7 });
    await ready();
    expect(pane().textContent).not.toContain("终止原因");
  });

  it.each(["quota-exceeded", "overloaded"] as const)("shows a pre-model %s on its own turn after a successful reroute", async code => {
    const first = timeline();
    first.spans = first.spans.filter(item => ["r1", "e1"].includes(item.spanId));
    Object.assign(first.spans.find(item => item.spanId === "e1")!, { state: "rejected", endAt: at("10:03"), resultStatus: "failed", error: "quota exceeded" });
    first.spans.push(span("r2", "routing", at("10:04"), at("10:05"), { attemptId: "att-r2", decisionId: "decision-2",
      routing: { routingMode: "fast", selectedBuddy: OPUS, reason: null, note: null } }),
    span("e2", "execution", at("10:06"), at("10:30"), { turnIndex: 2, attemptId: "att-2", turnId: "turn-2", buddy: OPUS, shutdownConfirmed: true, resultStatus: "ok" }));
    first.events = first.events.filter(item => item.kind === "dispatch");
    first.rows = [row({ state: "accepted", status: "completed", acceptedAt: at("10:31") })];
    const base = workflow({ state: "accepted" });
    // Older rejected turns are outside the compact record and still present in the audit.
    base.turns = base.turns.filter(item => item.turnIndex !== 1);
    const history = audit();
    history.turns = history.turns.map(item => item.turnIndex === 1 ? { ...item, state: "rejected", summary: null, providerRejection: { code } } : item);
    open({ step: 3, timeline: first, replies: { task: task({ state: "completed", workflow: { ...task().workflow, state: "accepted" } }), workflow: base, audit: history } });
    await ready();
    expect(pane().textContent).toContain("模型开始前被拒绝");
    expect(pane().textContent).toContain(code === "overloaded" ? "模型服务满载" : "额度耗尽");
    expect(pane().textContent).toContain("已改派");
    expect(pane().textContent).toContain(CODEX.model);
    expect(pane().textContent).not.toContain("失败");
    expect(chosenStep()).toContain("回合 1");
    fireEvent.click(timelineToggle());
    expect(stripSlice("span:e1")?.getAttribute("aria-label")).toContain("已改派");
    expect(stripSlice("span:r2")).toBeTruthy();
    await userEvent.setup().click(stripSlice("span:r2")!);
    expect(chosenStep()).toContain("路由");
    expect(document.querySelector("[data-slot=detail-header]")?.textContent).toContain("已验收");
  });

  it("shows no node for the session's reasoning or tool calls, and no placeholder for them", async () => {
    open({ step: 3 });
    await ready();
    expect(pane().textContent).not.toMatch(/推理|读取了|工具调用|会话内容/);
    expect(within(pane()).getByRole("group", { name: "结果" })).toBeTruthy();
  });
});

describe("a turn that is running", () => {
  function live(reminders = { overdue: true, possiblyStuck: true, lastNativeEventAt: null, toolInProgress: false }, activity: unknown = { phase: "tool-running", observedAt: at("11:11"), toolName: "Bash", lastToolActivityAt: at("11:11"), counts: { modelTurns: 7, toolCalls: 23 } }) {
    const running = timeline();
    Object.assign(running.spans.find(item => item.spanId === "e2")!, { endAt: null, state: "executing", shutdownConfirmed: false });
    const record = task({ state: "running", activeAttemptId: "att-2", selectedAttempt: { attemptId: "att-2", reminders }, activity });
    const current = workflow({ state: "executing" });
    return open({ step: 7, timeline: running, replies: { task: record, workflow: current, inquiries: { items: [inquiry({ attemptId: "att-2" })], more: false } } });
  }

  it("keeps a row at the bottom with the phase it is in and when it last said so, and counts the model turns and tool calls", async () => {
    live();
    await ready();
    const row = pane().querySelector("[data-slot=detail-live]") as HTMLElement;
    expect(row.textContent).toContain("工具执行中");
    expect(row.textContent).toContain("Bash");
    expect(row.textContent).toMatch(/上报 .*前/);
    expect(pane().querySelector("[data-slot=detail-band]")!.textContent).toContain("模型回合 7");
    expect(pane().querySelector("[data-slot=detail-band]")!.textContent).toContain("工具调用 23");
    expect(pane().textContent).toContain("已送达，等待答复");
    // A turn that is not finished has no result yet.
    expect(pane().textContent).not.toContain("第二轮：详情页已经按回合重做。");
  });

  it("calls a report of the phase alone unknown progress, and never an estimate of what is done", async () => {
    live({ overdue: false, possiblyStuck: false, lastNativeEventAt: null, toolInProgress: false }, { phase: "waiting-model", observedAt: at("11:29") });
    await ready();
    expect(pane().querySelector("[data-slot=detail-live]")!.textContent).toContain("进展未知");
    expect(pane().textContent).not.toMatch(/\d+\s*%/);
  });
});

describe("a Host's decision", () => {
  it("is named for the request it answers, with what was asked and what was decided, by whom and when", async () => {
    open({ step: 4 });
    await ready();
    expect(within(pane()).getByRole("heading", { name: "决定" })).toBeTruthy();
    const text = pane().textContent!;
    expect(text).toContain("需要读取样例目录");
    expect(text).toContain("已读完工作树");
    expect(text).toContain("核对样例目录");
    expect(text).toContain("读取后继续");
    expect(text).toContain("已记录处置");
    expect(text).toContain("Host");
    expect(text).toContain("已恢复授权范围");
    // What the blackboard says of why it waits is not shown.
    expect(text).not.toMatch(/the current turn|awaiting/i);
  });

  it("names a request still open, with another count when several wait, and offers no way to decide", async () => {
    const open2 = { requestId: "req-2", state: "open", createdAt: at("11:00"), decidedAt: null, routing: false,
      summary: "要不要扩大范围", reason: null, attempted: "已试过窄范围", neededWork: ["选一个范围"], expectedArtifacts: ["docs/x.md"], acceptance: "范围确定", preparationError: { code: "WORKSPACE_INVALID", message: "检出准备失败" } };
    const live = timeline();
    live.spans = live.spans.filter(item => !["e2", "q2"].includes(item.spanId));
    live.spans.push(span("h2", "host", at("11:00"), null, { state: "open", requestId: "req-2" }));
    live.events = live.events.filter(item => item.kind === "dispatch");
    live.rows = [row({ state: "awaiting-host", category: "host" })];
    open({ timeline: live, replies: { workflow: workflow({ state: "awaiting-host", activeRequest: open2 as never, counts: { turns: 2, openRequests: 3 } }) } });
    await ready();
    const text = pane().textContent!;
    expect(text).toContain("要不要扩大范围");
    expect(text).toContain("另有 2 项待决定");
    expect(text).toContain("WORKSPACE_INVALID");
    expect(text).toContain("检出准备失败");
    expect(text).toContain("docs/x.md");
    expect(within(pane()).getAllByText("等待 Host").length).toBeGreaterThan(0);
    expect(pane().querySelectorAll("input, textarea, select, form")).toHaveLength(0);
  });

  it("is a routing boundary for a request about routing: read, and nothing to fill in or to try again", async () => {
    const boundary = { requestId: "req-3", state: "open", createdAt: at("11:00"), decidedAt: null, routing: true,
      summary: "路由需要 Host 指定 buddy", reason: null, attempted: null, neededWork: [], expectedArtifacts: [], acceptance: null, preparationError: null };
    const live = timeline();
    live.spans = live.spans.filter(item => !["e2", "q2"].includes(item.spanId));
    live.spans.push(span("h3", "host", at("11:00"), null, { state: "open", requestId: "req-3" }));
    live.events = live.events.filter(item => item.kind === "dispatch");
    open({ timeline: live, replies: { workflow: workflow({ state: "awaiting-host", activeRequest: boundary as never, counts: { turns: 2, openRequests: 1 } }) } });
    await ready();
    expect(within(pane()).getByRole("heading", { name: "决定" })).toBeTruthy();
    expect(pane().textContent).toContain("路由需要 Host 指定 buddy");
    expect(within(pane()).queryByRole("button", { name: /重试|填入|使用此 buddy|接续/ })).toBeNull();
    expect(within(pane()).queryByLabelText(/buddy/)).toBeNull();
  });

  it("names a continuation for what it is, with who gave it and why", async () => {
    open({ step: 5 });
    await ready();
    expect(within(pane()).getByRole("heading", { name: "继续" })).toBeTruthy();
    expect(pane().textContent).toContain("恢复后继续");
    expect(pane().textContent).toContain("Host");
  });

  it("is told apart from a handoff, a takeover and an interrupt, which each have their own step", async () => {
    const changed = timeline();
    changed.events.push(event(4, "takeover", at("10:50")), event(5, "interrupt", at("10:55"), { actor: HOST, note: "暂时停下" }));
    const f = open({ timeline: changed, replies: { task: task({ state: "interrupted", workflow: { ...task().workflow, state: "interrupted" }, selectedAttempt: { result: { terminationReason: "forced-stop" } } }), workflow: workflow({ state: "interrupted", interruption: { eventId: 5, actor: HOST, note: "暂时停下" } }) } });
    await ready();
    // A change of buddy is the boundary between two turns; the takeover and the interrupt are their own marks.
    f.atStep(6);
    expect(pane().textContent).toContain("gpt-6.1-sol");
    expect(pane().textContent).toContain("claude-opus-5-5");
    await f.user.click(timelineToggle());
    fireEvent.click(stripSlice("event:4")!);
    await waitFor(() => expect(within(pane()).getByRole("heading", { level: 3, name: "接管" })).toBeTruthy());
    fireEvent.click(stripSlice("event:5")!);
    await waitFor(() => expect(within(pane()).getByRole("heading", { level: 3, name: "由 Host 打断" })).toBeTruthy());
    expect(within(pane()).getByText("打断发起", { selector: "dt" }).nextElementSibling?.textContent).toBe("由 Host 打断");
    expect(pane().textContent).toContain("暂时停下");
  });
});

describe("the acceptance", () => {
  const settled = () => {
    const found = timeline();
    found.events.push(event(4, "integrate", at("11:03")), event(5, "accept", at("11:05")));
    found.rows = [row({ state: "accepted", acceptedAt: at("11:05") })];
    return found;
  };
  const artifact: Artifact = { artifactId: "art-final", kind: "output", contentForm: "sealed-inline-v1", attemptId: "att-2", sealedEvidence: null, legacyEvidence: { manifestSha256: "5f0c81d2" + "0".repeat(52) + "e2a1" }, integrationSource: null, runId: null, generation: null, resultFile: null, unsealedChanges: false,
    diffPath: null, changedPaths: Array.from({ length: 14 }, (_, index) => `f${index}.ts`), partial: false, verified: null, final: null, cumulativePatch: null };
  const verified: Integration = { integrationId: "int-1", artifactId: "art-final", state: "verified", strategy: "merge", target: { path: "~/projects/hey-my-buddy", ref: "socu/console" },
    beforeCommit: "b7285470aa", afterCommit: "f6dfd59c11", verification: { version: null, mergeBaseCommit: null, expectedTree: null, differingPaths: [], conflictingPaths: [], adjustments: [], hostPaths: ["apps/console/src/tokens.css", "apps/console/src/button.tsx"], artifactMode: null, artifactOid: null, note: null }, hostPaths: ["apps/console/src/tokens.css", "apps/console/src/button.tsx"], note: null, actor: HOST, createdAt: at("11:03") };

  it("is the final artifact and the evidence that it was integrated, as the Host recorded it", async () => {
    open({ timeline: settled(), step: 8, replies: { workflow: workflow({ state: "accepted", artifacts: [artifact], finalArtifactId: "art-final", integrations: [verified] }), task: task({ acceptedAt: at("11:05") }) } });
    await ready();
    const text = pane().textContent!;
    expect(within(pane()).getByRole("heading", { name: "验收" })).toBeTruthy();
    expect(text).toContain("已验收");
    expect(text).toContain("art-final");
    expect(within(pane()).getByRole("button", { name: "art-final" }).getAttribute("aria-expanded")).toBe("true");
    expect(within(pane()).getByRole("button", { name: "已核实" }).getAttribute("aria-expanded")).toBe("true");
    const evidence = pane().textContent!;
    expect(evidence).toContain(artifact.legacyEvidence!.manifestSha256);
    expect(evidence).toContain("已核实");
    expect(evidence).toContain("合并");
    expect(evidence).toContain("~/projects/hey-my-buddy @ socu/console");
    // Nothing exceptional: no stop is unconfirmed and the ending was normal.
    expect(evidence).not.toContain("例外");
  });

  it("writes that an integration was not required with its reason, and that none was recorded as it is", async () => {
    const notRequired: Integration = { ...verified, state: "not-required", strategy: "not-required", target: null, beforeCommit: null, afterCommit: null, note: "只改了文档", hostPaths: [] };
    open({ timeline: settled(), step: 8, replies: { workflow: workflow({ state: "accepted", artifacts: [artifact], finalArtifactId: "art-final", integrations: [notRequired] }) } });
    await ready();
    expect(pane().textContent).toContain("无需整合");
    await userEvent.setup().click(within(pane()).getByRole("button", { name: "无需整合" }));
    expect(pane().textContent).toContain("只改了文档");
    cleanup();
    open({ timeline: settled(), step: 8, replies: { workflow: workflow({ state: "accepted", artifacts: [artifact], finalArtifactId: "art-final", integrations: [] }) } });
    await ready();
    expect(pane().textContent).toContain("整合证明未记录");
    // An integration of another artifact is no evidence for this one.
    cleanup();
    open({ timeline: settled(), step: 8, replies: { workflow: workflow({ state: "accepted", artifacts: [artifact], finalArtifactId: "art-final", integrations: [{ ...verified, artifactId: "art-other" }] }) } });
    await ready();
    expect(pane().textContent).toContain("整合证明未记录");
  });

  it("waits, for a delivered micro task, and says the acceptance is not yet", async () => {
    open({ step: 8 });
    await ready();
    expect(pane().textContent).toContain("等待验收");
    expect(chosenStep()).toContain("验收");
  });

  it("writes the review that sent the delivery back, and does not call it accepted", async () => {
    const sent = timeline();
    sent.events.push(event(4, "reject", at("11:06")));
    sent.rows = [row({ reviewRejectedAt: at("11:06"), reviewRejectionNote: "需要补充验证" })];
    open({ timeline: sent, step: 8, replies: { task: task({ reviewRejectedAt: at("11:06"), reviewRejectionNote: "需要补充验证" }) } });
    await ready();
    expect(pane().textContent).toContain("已打回");
    expect(pane().textContent).toContain("需要补充验证");
    expect(pane().textContent).not.toContain("已验收");
  });

  it("is, for a terminally cancelled micro task, the recorded cancellation as its own record, which does not count as acceptance", async () => {
    const failed = timeline();
    failed.events.push(event(4, "cancel", at("11:07")));
    failed.rows = [row({ state: "cancelled", status: "cancelled", conclusionStatus: "failed" })];
    const cancellation = { cancellationId: "c1", reason: null, executionStatus: "failed", note: "额度耗尽前把改动提取为部分成果",
      artifactId: "art-partial", attemptId: "att-2", actor: { role: "host" as const }, createdAt: at("11:07") };
    open({ timeline: failed, step: 8, replies: { workflow: workflow({ state: "cancelled", cancellation }), task: task({ state: "cancelled", workflow: { ...task().workflow, state: "cancelled" } }) } });
    await ready();
    const text = pane().textContent!;
    expect(text).toContain("取消决定");
    expect(text).toContain("失败 · 不计入验收");
    expect(text).toContain("Host");
    expect(text).toContain("att-2");
    expect(text).toContain("art-partial");
    expect(text).toContain("额度耗尽前把改动提取为部分成果");
    expect(text).not.toContain("已验收");
    cleanup();
    open({ timeline: failed, step: 8, replies: { workflow: workflow({ state: "cancelled", cancellation: { ...cancellation, executionStatus: "interrupted" } }) } });
    await ready();
    expect(pane().textContent).toContain("已打断 · 不计入验收");
  });

  it("writes only exceptions: a stop that is not confirmed, an ending that was not the normal one", async () => {
    const unconfirmed = workflow({ shutdown: { selfConfirmed: true, descendantsConfirmed: false, unconfirmedCount: 1 } });
    open({ step: 8, replies: { workflow: unconfirmed, task: task() } });
    await ready();
    expect(pane().textContent).toContain("例外");
    expect(pane().textContent).toContain("停止未确认 · 待核实执行 1 项");
    cleanup();
    open({ step: 8, replies: { task: task({ selectedAttempt: { attemptId: "att-2", result: { terminationReason: "grace-expired" } } }) } });
    await ready();
    expect(pane().textContent).toContain("有序收尾的宽限期到期后停止");
  });
});

describe("the detail is only read", () => {
  it("has no field to write in and asks the board only to read", async () => {
    const f = open();
    await ready();
    for (let index = 1; index <= 8; index += 1) {
      f.atStep(index);
      expect(document.querySelectorAll("[data-slot=task-detail] input, [data-slot=task-detail] textarea, [data-slot=task-detail] select, [data-slot=task-detail] form")).toHaveLength(0);
    }
    expect(Object.keys(f.reads).sort()).toEqual(["audit", "basis", "held", "inquiries", "task", "workflow"]);
  });

  it("names a turn's buddy only as it was recorded for the turn, never as the micro task's current one", async () => {
    open({ step: 3, replies: { workflow: workflow({ buddy: OPUS }) } });
    await ready();
    expect(pane().querySelector("[data-slot=detail-band]")!.textContent).toContain(CODEX.model);
    expect(pane().querySelector("[data-slot=detail-band]")!.textContent).not.toContain(OPUS.model);
  });
});

it("opens and highlights the exact inquiry in its turn, then scrolls it into view", async () => {
  const found = timeline();
  const containing = found.spans.find(item => item.attemptId === "att-1" && item.kind === "execution")!;
  containing.inquiries = [{ inquiryId: "inq-1", createdAt: at("10:20"), state: "delivered" }];
  found.spans.unshift({ ...containing, spanId: "another-task-question", runId: "another-task" });
  const scroll = vi.fn();
  const original = HTMLElement.prototype.scrollIntoView;
  HTMLElement.prototype.scrollIntoView = scroll;
  try {
    open({ origin: "inquiry:inq-1", timeline: found, replies: { inquiries: { items: [inquiry({ messageId: "different-message-id", inquiryId: "inq-1" })], more: false } } });
    await ready();
    await waitFor(() => expect(document.querySelector('[data-item-key="inquiry:inq-1"]')?.getAttribute("data-highlighted")).toBe("true"));
    expect(pane().textContent).toContain("回合 1");
    expect(stripSlice("inquiry:inq-1")!.getAttribute("aria-pressed")).toBe("true");
    expect(scroll).toHaveBeenCalledWith(expect.objectContaining({ block: "center" }));
  } finally { HTMLElement.prototype.scrollIntoView = original; }
});

it("can close the detail while its first read is pending or has failed", async () => {
  const reads = client();
  vi.mocked(reads.task).mockImplementation(() => new Promise(() => {}));
  const pending = open({ client: reads });
  await pending.user.click(screen.getByRole("button", { name: "收起详情" }));
  expect(pending.onBack).toHaveBeenCalledOnce();
  cleanup();
  vi.mocked(reads.task).mockRejectedValue(new Error("missing task"));
  const failed = open({ client: reads });
  await screen.findByRole("heading", { name: "读取微任务失败" });
  await failed.user.click(screen.getByRole("button", { name: "收起详情" }));
  expect(failed.onBack).toHaveBeenCalledOnce();
});
