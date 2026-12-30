import { fixtureCoverage } from "./test-fixtures";
import { act, cleanup, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { I18nextProvider } from "react-i18next";
import { createInstance } from "i18next";
import zh from "../i18n/zh/taskDetail";
import { TooltipProvider } from "../components/ui/tooltip";
import SessionPanel from "./SessionPanel";
import type { SessionClient } from "./use-session";
import { SESSION_PAGE_SIZE } from "./use-session";

// The panel's reads start inside the fake observer's callback, outside any
// testing-library interaction, so the React act environment is declared here.
(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true;

// jsdom has no IntersectionObserver. The panel needs one whose callback the test
// fires the way the browser fires it when the top sentinel comes into view; the
// sentinel is the only observed element marked aria-hidden.
type Trigger = { callback: (entries: IntersectionObserverEntry[]) => void; targets: Element[] };
const observers: Trigger[] = [];
class FakeIntersectionObserver {
  private readonly entry: Trigger;
  constructor(callback: () => void) { this.entry = { callback, targets: [] }; observers.push(this.entry); }
  observe(target: Element) { this.entry.targets.push(target); }
  unobserve() {}
  disconnect() { this.entry.targets.length = 0; }
}
const topObserver = () => observers.find(item => item.targets.some(target => target.getAttribute("aria-hidden") === "true"));
const reachTop = async () => {
  // The page text can commit before the passive effect registers its observer.
  // Wait for that actual readiness condition; no scroll event is lost because
  // IntersectionObserver reports the current intersection on observe().
  const panel = await waitFor(() => {
    const observed = topObserver();
    expect(observed, "the panel observes its top sentinel").toBeTruthy();
    return observed!;
  });
  await act(() => { panel.callback([{ isIntersecting: true } as IntersectionObserverEntry]); });
};

const event = (text: string) => ({ sessionId: "attempt", update: { sessionUpdate: "agent_message_chunk", content: { type: "text", text } } });
const page = (before: number, count: number, hasEarlier: boolean) => ({ state: "ended", stopped: null, coverage: fixtureCoverage, before, after: before + count, hasEarlier, events: Array.from({ length: count }, (_, index) => event(`第 ${before + index} 条记录`)) });

let i18n: ReturnType<typeof createInstance>;
beforeEach(async () => {
  vi.stubGlobal("IntersectionObserver", FakeIntersectionObserver);
  // jsdom has no layout. Publish the short initial content measurement so the
  // library can finish positioning before the panel observes earlier history.
  vi.stubGlobal("ResizeObserver", class {
    constructor(private callback: ResizeObserverCallback) {}
    observe(target: Element) { queueMicrotask(() => this.callback([{ target, contentRect: { height: 0 } } as ResizeObserverEntry], this as unknown as ResizeObserver)); }
    unobserve() {}
    disconnect() {}
  });
  i18n = createInstance();
  await i18n.init({ lng: "zh", resources: { zh: { taskDetail: zh } } });
});
afterEach(() => { cleanup(); observers.length = 0; vi.unstubAllGlobals(); vi.restoreAllMocks(); });

function renderPanel(client: SessionClient) {
  return render(<TooltipProvider><I18nextProvider i18n={i18n}><SessionPanel client={client} taskId="task" attemptId="attempt" harness="zcode" taskText="任务" checkoutRoot="/project" active/></I18nextProvider></TooltipProvider>);
}

it("uses the verified call when a final poll adds the decision without adding events", async () => {
  const call = (toolCallId: string, title: string, status: string) => ({
    sessionId: "attempt", update: { sessionUpdate: "tool_call", toolCallId, title, kind: "other", status },
  });
  const events = [
    call("rejected", "submit_decision", "failed"),
    call("accepted", "Submit a routing decision", "completed"),
    event("Done."),
  ];
  const decision = { buddyId: "chosen", note: "Verified routing decision", evidence: [{ kind: "modelProfile", ref: "fixture-model" }] };
  const session = vi.fn().mockResolvedValueOnce({ ...page(0, events.length, false), state: "running", events })
    .mockResolvedValueOnce({ ...page(events.length, 0, false), acceptedDecision: { callId: "accepted", decision } });
  const { container } = renderPanel({ session });
  const answer = await screen.findByText(decision.note);
  expect(answer.closest('[data-session-row="answer"]')?.getAttribute("data-session-block")).toBe("tool:accepted");
  expect(container.querySelectorAll('[data-session-row="answer"]')).toHaveLength(1);
  expect(screen.getByText("Done.").closest('[data-session-row="note"]')).toBeTruthy();
  expect(container.querySelector('[data-session-tool="tool:rejected"] [data-status="failed"]')).toBeTruthy();
});

describe("reaching the top of the transcript", () => {
  it("reads the earlier page once, announces it quietly and stops at the beginning", async () => {
    let deliverEarlier!: (value: unknown) => void;
    const session = vi.fn().mockResolvedValueOnce(page(SESSION_PAGE_SIZE, 3, true))
      .mockImplementationOnce(() => new Promise(resolve => { deliverEarlier = resolve; }));
    renderPanel({ session });
    expect(await screen.findByText("第 258 条记录")).toBeTruthy();
    expect(screen.queryByText("正在读取更早内容…")).toBeNull();

    await reachTop();
    expect(session).toHaveBeenCalledTimes(2);
    expect(session.mock.calls[1][2]).toEqual({ before: SESSION_PAGE_SIZE, limit: SESSION_PAGE_SIZE });
    expect(screen.getByText("正在读取更早内容…").getAttribute("role")).toBe("status");
    // The read is in flight: reaching the top again must not start a second one.
    await reachTop();
    await reachTop();
    expect(session).toHaveBeenCalledTimes(2);

    await act(async () => { deliverEarlier(page(0, 3, false)); });
    expect(screen.queryByText("正在读取更早内容…")).toBeNull();
    expect(screen.getByText("第 0 条记录")).toBeTruthy();
    // The beginning has been reached: no page is earlier, so nothing more is read.
    await waitFor(() => expect(topObserver()).toBeUndefined());
    expect(session).toHaveBeenCalledTimes(2);
  });

  it("polls additions without observing history when no earlier page exists", async () => {
    const session = vi.fn().mockResolvedValueOnce({ ...page(0, 2, false), state: "running" }).mockResolvedValueOnce(page(2, 2, false));
    renderPanel({ session });
    expect(await screen.findByText("第 1 条记录")).toBeTruthy();
    // No earlier page can be read, so the top sentinel is not even attached and
    // no intersection can disturb the follow state.
    expect(observers.filter(item => item.targets.some(target => target.getAttribute("aria-hidden") === "true"))).toEqual([]);
    await screen.findByText("第 3 条记录");
    expect(session).toHaveBeenCalledTimes(2);
    expect(session.mock.calls[1][2]).toEqual({ after: 2, limit: SESSION_PAGE_SIZE });
  });

  it("qualifies the tab summary while earlier pages remain unloaded", async () => {
    const tabsSide = document.createElement("span");
    document.body.append(tabsSide);
    try {
      const session = vi.fn().mockResolvedValueOnce(page(SESSION_PAGE_SIZE, 2, true))
        .mockResolvedValueOnce(page(0, 2, false));
      render(<TooltipProvider><I18nextProvider i18n={i18n}><SessionPanel client={{ session }} taskId="task" attemptId="attempt" harness="zcode" taskText="任务" checkoutRoot="/project" tabsSide={tabsSide} active/></I18nextProvider></TooltipProvider>);
      expect(await screen.findByText("第 257 条记录")).toBeTruthy();
      expect(tabsSide.querySelector('[data-slot="session-summary"]')?.textContent).toBe("已加载 2 条消息");
      await reachTop();
      expect(await screen.findByText("第 0 条记录")).toBeTruthy();
      expect(tabsSide.querySelector('[data-slot="session-summary"]')?.textContent).toBe("4 条消息");
    } finally {
      tabsSide.remove();
    }
  });

  it("retries a failed earlier page in place on an ended session", async () => {
    const session = vi.fn()
      .mockResolvedValueOnce(page(SESSION_PAGE_SIZE, 2, true))
      .mockRejectedValueOnce(new Error("temporary read failure"))
      .mockResolvedValueOnce(page(0, 2, false));
    render(<TooltipProvider><I18nextProvider i18n={i18n}><SessionPanel client={{ session }} taskId="task" attemptId="attempt" harness="zcode" taskText="任务" checkoutRoot="/project" active/></I18nextProvider></TooltipProvider>);
    expect(await screen.findByText("第 257 条记录")).toBeTruthy();
    await reachTop();
    const banner = await screen.findByRole("alert");
    expect(banner.getAttribute("data-slot")).toBe("session-earlier-error");
    // Loaded transcript stays visible in place while the earlier page error is shown.
    expect(screen.getByText("第 257 条记录")).toBeTruthy();
    await act(async () => { screen.getByRole("button", { name: "重试读取" }).click(); });
    expect(await screen.findByText("第 0 条记录")).toBeTruthy();
    expect(screen.queryByRole("alert")).toBeNull();
    expect(session).toHaveBeenCalledTimes(3);
    expect(session.mock.calls[2]![2]).toMatchObject({ before: SESSION_PAGE_SIZE });
  });
});
