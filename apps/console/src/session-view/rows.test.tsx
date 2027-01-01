import { fixtureCoverage } from "./test-fixtures";
import { cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it } from "vitest";
import { I18nextProvider } from "react-i18next";
import { createInstance } from "i18next";
import zh from "../i18n/zh/taskDetail";
import en from "../i18n/en/taskDetail";
import { TooltipProvider } from "../components/ui/tooltip";
import { SessionBlocks, CallSummary } from "./SessionBlocks";
import { Answer } from "./Answer";
import { MessageResponse } from "./Markdown";
import { HighlightedCode } from "./MarkdownCode";
import { parseSession, records, type SessionPage } from "./types";
import { sessionBlocks } from "./blocks";
import { sessionRows, toolObject, displayPath, unwrappedCommand, taskExcerpt, answerContent, markerBody, commandFirstLine, groupStatus } from "./rows";

const project = "/home/worker/project";
const tool = (id: string, kind = "read", extra = {}) => ({ sessionUpdate: "tool_call", toolCallId: id, title: id, kind, status: "completed", ...extra });
const message = (text: string, extra = {}) => ({ sessionUpdate: "agent_message_chunk", content: { type: "text", text }, ...extra });
const rows = (updates: unknown[], acceptedDecision?: SessionPage["acceptedDecision"], state: SessionPage["state"] = "ended") =>
  sessionRows(sessionBlocks(records(parseSession({ state, stopped: null, coverage: fixtureCoverage, before: 0, after: 10, hasEarlier: false, events: updates.map(update => ({ sessionId: "attempt", update })) }))), acceptedDecision, state);
afterEach(cleanup);

describe("session rows", () => {
  it("groups adjacent tools across type-only markers, counts categories and failures, and keeps real prose in order", () => {
    const result = rows([message("I will read"), tool("a"), message("[collabAgentToolCall]", { _meta: { nativeItemId: "m", contentSegment: "main", marker: true, nativeType: "collabAgentToolCall" } }), tool("b", "execute", { status: "failed" }), tool("c"), message("I found the cause"), tool("d", "edit"), message("[review]\nReview details", { _meta: { nativeItemId: "review", contentSegment: "main", marker: true } }), message("Done")]);
    expect(result.map(row => row.type)).toEqual(["note", "calls", "note", "tool", "marker", "answer"]);
    expect(result[1]).toMatchObject({ counts: { read: 2, execute: 1 }, failed: 1, items: [{ key: "tool:a" }, { type: "message" }, { key: "tool:b" }, { key: "tool:c" }] });
    expect(rows([tool("one"), message("[activity]", { _meta: { nativeItemId: "m", contentSegment: "main", marker: true } })])[0]).toMatchObject({ type: "tool", markers: [{ type: "message" }] });
  });
  it("opens the first call independently while its group stays open", () => {
    const expanded = new Set<string>();
    const result = rows([tool("first"), tool("second")]);
    const view = () => <TooltipProvider><SessionBlocks rows={result} taskText="Task" checkoutRoot={project} expansion={{ expanded: new Set(expanded), toggle: (key, open) => { if (open) expanded.add(key); else expanded.delete(key); rerender(view()); } }}/></TooltipProvider>;
    const { rerender } = render(view());
    const group = screen.getByRole("button", { name: "读取 2 个文件已完成" });
    fireEvent.click(group);
    const first = screen.getByRole("button", { name: /^first/ });
    expect(first.getAttribute("aria-expanded")).toBe("false");
    fireEvent.click(first);
    expect(first.getAttribute("aria-expanded")).toBe("true");
    expect(group.getAttribute("aria-expanded")).toBe("true");
    expect(screen.getByRole("button", { name: /^second/ }).getAttribute("aria-expanded")).toBe("false");
  });
  it.each(["checkpoint", "answer_inquiry", "finish_turn", "prior_sessions", "list_session_entries", "read_session_entry"])("separates the %s blackboard action from call groups and keeps its details", action => {
    const rawInput = { cursor: 1 };
    const rawOutput = { entries: ["recorded detail"] };
    const result = rows([
      tool("read-a"), tool("read-b"),
      tool(action, "other", { title: `mcp__blackboard__hey_my_buddy_${action}`, rawInput, rawOutput }),
      tool("edit-a", "edit"), tool("edit-b", "edit"),
    ]);
    expect(result.map(row => row.type)).toEqual(["calls", "blackboard", "calls"]);
    expect(result[1]).toMatchObject({ action, tool: { update: { rawInput, rawOutput } } });
  });
  it("keeps interim messages as notes when tools follow, and lets blackboard actions follow an answer", () => {
    expect(rows([{ ...message("Role prompt"), sessionUpdate: "user_message_chunk" }, { ...message("Thinking"), sessionUpdate: "agent_thought_chunk" }, message("First"), tool("call"), message("Last"), tool("after")]).map(row => row.type)).toEqual(["task", "reasoning", "note", "tool", "note", "tool"]);
    expect(rows([message("Done"), tool("checkpoint", "other", { title: "mcp__hmb__hey_my_buddy_checkpoint" })]).map(row => row.type)).toEqual(["answer", "blackboard"]);
    expect(taskExcerpt("# Title\n\nFirst\nSecond\nThird")).toEqual({ title: "Title", opening: "First\nSecond" });
  });
  it("uses native StructuredOutput outcome as the answer instead of the interim note", () => {
    const outcome = { disposition: "completed", summary: "Complete", needed: null };
    const result = rows([message("I found the source"), tool("finish", "other", { title: "StructuredOutput", rawInput: { outcome } }), { sessionUpdate: "tool_call_update", toolCallId: "finish", status: "in_progress" }, { sessionUpdate: "tool_call_update", toolCallId: "finish", status: "completed" }]);
    expect(result.map(row => row.type)).toEqual(["note", "answer"]);
    expect(result[1]).toMatchObject({ content: { format: "fields", value: outcome } });
    expect(answerContent(' {"buddyId":null,"note":"No candidate","evidence":[]} ')).toMatchObject({ format: "fields", value: { buddyId: null } });
    expect(answerContent("ordinary prose")).toEqual({ format: "markdown", text: "ordinary prose" });
  });
  it("shows the verified submission between the failed attempt and the closing note", () => {
    const decision = { buddyId: "chosen", note: "Fits", evidence: [{ kind: "modelProfile", ref: "fixture-model" }] };
    const title = "submit_decision";
    const result = rows([
      tool("rejected", "other", { title, status: "failed" }),
      tool("accepted", "other", { title, rawInput: { arguments: { note: "Native input" } } }),
      message("Done."),
    ], { callId: "accepted", decision });
    expect(result.map(row => row.type)).toEqual(["tool", "answer", "note"]);
    expect(result[0]).toMatchObject({ tool: { update: { status: "failed" } } });
    expect(result[1]).toEqual({ type: "answer", key: "tool:accepted", content: { format: "fields", value: decision },
      copyText: JSON.stringify(decision, null, 2) });
    expect(result[2]).toMatchObject({ message: { update: { content: { text: "Done." } } } });
  });
  it("matches the Antigravity title by call ID and retains the rejected duplicate", () => {
    const decision = { buddyId: null, note: "Abstain" };
    const result = rows([
      tool("accepted", "other", { title: "Submit a routing decision" }),
      tool("duplicate", "other", { title: "mcp_hey_my_buddy_snapshot_submit_decision",
        rawOutput: { response: { error: { code: "decision-already-accepted" } } } }),
      message("Done."),
    ], { callId: "accepted", decision });
    expect(result.map(row => row.type)).toEqual(["answer", "tool", "note"]);
    expect(result[0]).toMatchObject({ key: "tool:accepted", content: { format: "fields", value: decision } });
    expect(result[1]).toMatchObject({ key: "tool:duplicate", tool: { update: { status: "failed" } } });
  });
  const fallbackDecision = { buddyId: "chosen", note: "Fits" };
  it.each([fallbackDecision, JSON.stringify(fallbackDecision)])("decodes Codex arguments during a running session only with an explicit acceptance receipt", argumentsValue => {
    const text = JSON.stringify({ response: { data: { accepted: true } } });
    const result = rows([
      tool("accepted", "other", { title: "submit_decision", rawInput: { arguments: argumentsValue },
        rawOutput: { result: { success: true, contentItems: [{ type: "inputText", text }] } } }),
      message("Done."),
    ], undefined, "running");
    expect(result.map(row => row.type)).toEqual(["answer", "note"]);
    expect(result[0]).toMatchObject({ content: { format: "fields", value: fallbackDecision } });
    const endedUnverified = rows([
      tool("accepted", "other", { title: "submit_decision", rawInput: { arguments: argumentsValue },
        rawOutput: { result: { success: true, contentItems: [{ type: "inputText", text }] } } }),
      message("Done."),
    ], undefined, "ended");
    expect(endedUnverified.map(row => row.type)).toEqual(["tool", "note"]);
    const wrappedAgy = rows([
      tool("accepted", "other", { title: "MCP Tool submit_decision",
        rawInput: { ServerName: "hey_my_buddy_snapshot", ToolName: "submit_decision", Arguments: argumentsValue },
        rawOutput: { response: { data: { accepted: true } } } }),
      message("Done."),
    ], undefined, "running");
    expect(wrappedAgy.map(row => row.type)).toEqual(["answer", "note"]);
    expect(wrappedAgy[0]).toMatchObject({ content: { format: "fields", value: fallbackDecision } });
  });
  it("keeps wrapped ZCode errors and calls without a usable acceptance receipt out of the answer", () => {
    const title = "mcp__hey_my_buddy_snapshot__submit_decision";
    const content = [{ type: "text", text: JSON.stringify({ response: { error: { code: "answer-shape" } } }) }];
    const result = rows([
      tool("rejected", "other", { title, rawInput: fallbackDecision, rawOutput: { success: true, content } }),
      tool("no-receipt", "other", { title, rawInput: fallbackDecision, rawOutput: { success: true } }),
      tool("failed", "other", { title, status: "failed", rawInput: fallbackDecision,
        rawOutput: { response: { data: { accepted: true } } } }),
      message("Done."),
    ]);
    expect(result.map(row => row.type)).toEqual(["calls", "note"]);
    expect(result[0]).toMatchObject({ failed: 2, items: [
      { key: "tool:rejected", update: { status: "failed" } },
      { key: "tool:no-receipt", update: { status: "completed" } },
      { key: "tool:failed", update: { status: "failed" } },
    ] });
  });
  it("keeps diff markers collapsed and renders their literal body as diff code, never Markdown", async () => {
    const text = "[turn/diff/updated]\ndiff --git a/test.py b/test.py\n--- a/test.py\n+++ b/test.py\n@@ -1 +1 @@\n- old\n+ **literal** <img src=x>";
    const result = rows([message(text, { _meta: { nativeItemId: "turn", contentSegment: "turn/diff/0", marker: true, nativeType: "turn/diff/updated", replace: true } })]);
    const expanded = new Set<string>();
    const view = () => <TooltipProvider><SessionBlocks rows={result} taskText="Task" checkoutRoot={project} expansion={{ expanded: new Set(expanded), toggle: (key, open) => { if (open) expanded.add(key); else expanded.delete(key); rerender(view()); } }}/></TooltipProvider>;
    const { container, rerender } = render(view());
    expect(container.textContent).not.toContain("diff --git");
    fireEvent.click(screen.getByRole("button", { name: "本回合的改动" }));
    expect(container.textContent).toContain("**literal** <img src=x>");
    expect(container.textContent).not.toContain("[turn/diff/updated]");
    expect(container.querySelector("img,strong,[data-streamdown]")).toBeNull();
    expect(result[0].type === "marker" && markerBody(result[0].message)).toBe(text.slice(text.indexOf("\n") + 1));
    await waitFor(() => expect(container.querySelector('[style*="--shiki-light"]')).not.toBeNull());
  });
  it("shows command output without decomposed commandActions, cwd or other input fields", () => {
    const result = rows([tool("run", "execute", { rawInput: { command: "echo done", cwd: project, commandActions: [{ type: "unknown", command: "echo done" }] }, content: [{ type: "content", content: { type: "text", text: "done" } }] })]);
    const { container } = render(<TooltipProvider><SessionBlocks rows={result} taskText="Task" checkoutRoot={project} expansion={{ expanded: new Set(["tool:run"]), toggle: () => {} }}/></TooltipProvider>);
    expect(container.textContent).toContain("done");
    expect(container.textContent).not.toContain("commandActions");
    expect(container.textContent).not.toContain("cwd");
    expect(container.querySelector("dl")).toBeNull();
  });
  for (const [shape, kind, rawOutput] of [
    ["Claude string", "read", "unique result"],
    ["Codex command", "execute", { aggregatedOutput: "unique result", exitCode: 0, durationMs: 12 }],
    ["Codex edit", "edit", { changes: [{ path: "main.py", diff: "unique result" }] }],
    ["ZCode content", "read", { content: "unique result", lineCount: 1, truncated: false }],
  ] as const) it(`renders only the body for ${shape} results`, () => {
    const result = rows([tool("one", kind, { rawOutput, content: [{ type: "content", content: { type: "text", text: "unique result" } }] })]);
    const { container } = render(<TooltipProvider><SessionBlocks rows={result} taskText="Task" checkoutRoot={project} expansion={{ expanded: new Set(["tool:one"]), toggle: () => {} }}/></TooltipProvider>);
    expect(container.querySelectorAll('[data-slot="session-output"]')).toHaveLength(1);
    expect(container.querySelector('[data-slot="session-output"]')?.textContent).toBe("unique result");
    expect(container.querySelector('[data-slot="session-result"]')).toBeNull();
  });
  it("shows non-null result fields only when a command has no body, preserving zero and false", () => {
    const result = rows([tool("empty", "execute", { rawInput: { command: "true" }, rawOutput: { aggregatedOutput: null, exitCode: 0, durationMs: 17, truncated: false, error: null } })]);
    const { container } = render(<TooltipProvider><SessionBlocks rows={result} taskText="Task" checkoutRoot={project} expansion={{ expanded: new Set(["tool:empty"]), toggle: () => {} }}/></TooltipProvider>);
    expect(container.querySelector('[data-slot="session-output"]')).toBeNull();
    expect([...container.querySelectorAll('[data-slot="session-result"] dt')].map(node => node.textContent)).toEqual(["exitCode", "durationMs", "truncated"]);
    expect([...container.querySelectorAll('[data-slot="session-result"] dd')].map(node => node.textContent)).toEqual(["0", "17", "false"]);
  });
  it("unwraps the full multiline command while showing only its first line in the row", () => {
    const command = "/bin/zsh -lc 'printf first\nprintf second'";
    expect(unwrappedCommand(command)).toBe("printf first\nprintf second");
    expect(commandFirstLine(command)).toBe("printf first");
    expect(commandFirstLine("first\r\nsecond")).toBe("first");
    expect(unwrappedCommand("sh -cl 'echo '\\''quoted'\\'''" )).toBe("echo 'quoted'");
    const result = rows([tool("multiline", "execute", { rawInput: { command } })]);
    const { container } = render(<TooltipProvider><SessionBlocks rows={result} taskText="Task" checkoutRoot={project} expansion={{ expanded: new Set(["tool:multiline"]), toggle: () => {} }}/></TooltipProvider>);
    expect(screen.getByRole("button", { name: "printf first已完成" }).textContent).toBe("printf first");
    expect(container.textContent).toContain("$ printf first\nprintf second");
    expect(container.textContent).not.toContain("/bin/zsh");
  });
  for (const language of ["zh", "en"]) it(`names and separately counts markers and quotes search objects in ${language}`, async () => {
    const i18n = createInstance(); await i18n.init({ lng: language, resources: { zh: { taskDetail: zh }, en: { taskDetail: en } } });
    const marker = (type: string, id: number, text = `[${type}]`) => message(text, { _meta: { nativeItemId: `${id}`, contentSegment: "main", marker: true, nativeType: type } });
    const result = rows([tool("a"), marker("subAgentActivity", 1), tool("b", "search", { rawInput: { pattern: "0\\.48\\.0|no-tools", glob: "!src/assets/**" } }), marker("subAgentActivity", 2), marker("contextCompaction", 3), marker("newNativeType", 4), message("Next"), tool("single"), marker("subAgentActivity", 5), marker("contextCompaction", 6, "[contextCompaction]\nRetained body")]);
    const { container } = render(<I18nextProvider i18n={i18n}><TooltipProvider><SessionBlocks rows={result} taskText="Task" checkoutRoot={project} expansion={{ expanded: new Set([result[0].key, "tool:single"]), toggle: () => {} }}/></TooltipProvider></I18nextProvider>);
    const names = language === "zh" ? ["子代理活动", "上下文压缩", "标记 · newNativeType"] : ["Subagent activity", "Context compaction", "Marker · newNativeType"];
    const summary = container.querySelector('[data-session-row="calls"] button')!;
    expect(summary.textContent).toContain(`${names[0]} 2 ${language === "zh" ? "次" : "times"}`);
    expect(summary.textContent).toContain(`${names[1]} 1 ${language === "zh" ? "次" : "time"}`);
    expect(summary.textContent).toContain(names[2]);
    for (const name of names) expect(container.querySelector('[data-slot="session-call-group"]')?.textContent).toContain(name);
    expect(container.querySelector('[data-session-row="tool"]')?.textContent).toContain(names[0]);
    expect(container.querySelector('[data-session-row="marker"] button')?.textContent).toBe(names[1]);
    expect(container.textContent).not.toContain("[subAgentActivity]");
    expect(container.textContent).not.toContain("[contextCompaction]");
    expect(container.textContent).toContain("“0\\.48\\.0|no-tools” !src/assets/**");
  });
  for (const [statuses, expected] of [
    [["completed", "completed"], "completed"], [["completed", "failed"], "failed"],
    [["completed", "in_progress"], "in_progress"], [["failed", "in_progress"], "in_progress"],
    [["completed", "pending"], "pending"], [["completed", undefined], undefined],
  ] as const) it(`shares the row status icon for group states ${statuses.join(",")}`, () => {
    const result = rows(statuses.map((status, index) => tool(`${index}`, "read", { status })));
    const group = result[0]; if (group.type !== "calls") throw Error("Expected calls");
    expect(groupStatus(group)).toBe(expected);
    const { container } = render(<TooltipProvider><CallSummary group={group}/></TooltipProvider>);
    const status = container.querySelector('[data-slot="session-call-status"]')!;
    expect(status.getAttribute("data-status")).toBe(expected ?? "unrecorded");
    if (expected === "in_progress") expect(status.querySelector(".motion-safe\\:animate-spin")).not.toBeNull();
    if (expected === "failed") expect(status.classList.contains("text-fail")).toBe(true);
    if (expected === "completed") expect(status.classList.contains("text-ink3")).toBe(true);
  });
  it("labels a review Router task separately and lays its JSON answer out in buddy, note, evidence order", () => {
    const prompt = "ROLE: Router buddy\nPick within the review constraints.";
    const result = rows([{ ...message(prompt), sessionUpdate: "user_message_chunk" }, message(JSON.stringify({ evidence: ["Allowed"], note: "Fits", buddyId: "chosen", extra: { empty: [], other: {} } }))]);
    const first = result[0];
    if (first.type !== "task") throw Error("Expected task");
    const { container } = render(<TooltipProvider><SessionBlocks rows={result} taskText="# Micro task title\nOpening" checkoutRoot={project} routingMode="review" expansion={{ expanded: new Set([first.key]), toggle: () => {} }}/></TooltipProvider>);
    expect(container.textContent).toContain("为此微任务选择 buddy（审阅模式）");
    expect(container.textContent).toContain("Micro task title");
    for (const line of prompt.split("\n")) expect(container.textContent).toContain(line);
    const answer = container.querySelector('[data-session-row="answer"]')!;
    expect([...answer.querySelectorAll(":scope [data-slot=session-answer-fields] > div > dt")].slice(0, 3).map(node => node.textContent)).toEqual(["选中的 buddy", "说明", "依据"]);
    expect(answer.textContent).toContain("chosen");
    expect(answer.textContent).toContain("[]");
    expect(answer.textContent).toContain("{}");
    expect(answer.querySelector("pre")).toBeNull();
  });
  it("extracts objects by category and shortens only paths, keeping commands and URLs intact", () => {
    const objects = [
      tool("Read", "read", { rawInput: { file_path: project + "/src/main.py" } }),
      tool("Edit", "edit", { rawInput: { notebook_path: "/home/worker/notes.ipynb" } }),
      tool("Run", "execute", { rawInput: { command: "/bin/zsh -lc 'rg main\nprintf done'" } }),
      tool("Search", "search", { rawInput: { pattern: "main", glob: "src/**" } }),
      tool("Fetch", "fetch", { rawInput: { url: "https://example.com" } }),
      tool("No input", "other", { locations: [{ path: project + "/README.md" }] }),
      tool("Old title", "read"),
    ];
    const blocks = sessionBlocks(records(parseSession({ state: "ended", stopped: null, coverage: fixtureCoverage, before: 0, after: 1, hasEarlier: false, events: objects.map(update => ({ sessionId: "x", update })) })));
    expect(blocks.map(block => block.type === "tool" && toolObject(block.update, project, pattern => `“${pattern}”`))).toEqual(["src/main.py", "~/notes.ipynb", "rg main", "“main” src/**", "https://example.com", "README.md", "Old title"]);
    expect(displayPath(project + "-other/src", project)).toBe("~/project-other/src");
    expect(displayPath("C:\\Users\\worker\\notes.txt", project)).toBe("~\\notes.txt");
    expect(unwrappedCommand('bash -c "echo test"')).toBe("echo test");
  });
  for (const [language, expected] of [["zh", "读取 2 个文件 · 执行 1 条命令1 次失败"], ["en", "Read 2 files · Ran 1 command1 failure"]]) it(`summarizes counts and failures in ${language}`, async () => {
    const i18n = createInstance(); await i18n.init({ lng: language, resources: { zh: { taskDetail: zh }, en: { taskDetail: en } } });
    const group = rows([tool("a"), tool("b"), tool("c", "execute", { status: "failed" })])[0];
    if (group.type !== "calls") throw Error("Expected calls");
    const { container } = render(<I18nextProvider i18n={i18n}><TooltipProvider><CallSummary group={group}/></TooltipProvider></I18nextProvider>);
    expect(container.textContent).toBe(expected);
  });
  it("renders one disclosure per call with direct fields and a lossless output preview", async () => {
    const result = rows([tool("search", "search", { rawInput: { pattern: "main", glob: "**/*.py", path: project }, content: [{ type: "content", content: { type: "text", text: Array.from({ length: 20 }, (_, n) => `line ${n}`).join("\n") } }] })]);
    const expanded = new Set(["tool:search"]);
    const view = (next: Set<string>) => <TooltipProvider><SessionBlocks rows={result} taskText="# Task\nOpening" checkoutRoot={project} expansion={{ expanded: next, toggle: (key, open) => { if (open) expanded.add(key); else expanded.delete(key); rerender(view(new Set(expanded))); } }}/></TooltipProvider>;
    const { container, rerender } = render(view(expanded));
    expect(screen.getByText("pattern")).toBeTruthy();
    expect(screen.getByText(".")).toBeTruthy();
    expect(container.textContent).toContain("line 13"); expect(container.textContent).not.toContain("line 19");
    fireEvent.click(screen.getByRole("button", { name: "展开其余 6 行" }));
    expect(container.textContent).toContain("line 19");
    expect(container.querySelectorAll('[data-slot="trace-collapsible"]')).toHaveLength(1);
  });
  it("renders ANSI output without escape sequences or links and keeps every fenced-code line", async () => {
    const { container } = render(<><HighlightedCode code={"\u001b[31mfailed\u001b[0m https://example.com"} language="ansi"/><MessageResponse>{"```text\n" + Array.from({ length: 20 }, (_, index) => `line ${index}`).join("\n") + "\n```"}</MessageResponse></>);
    await waitFor(() => expect(container.textContent).not.toContain("\u001b[31m"));
    expect(container.textContent).toContain("failed https://example.com");
    expect(container.textContent).toContain("line 19");
    expect(container.querySelector("a")).toBeNull();
    expect(screen.queryByRole("alert")).toBeNull();
  });
  it("keeps model HTML, images and local or unsafe links inert while rendering Markdown", async () => {
    const { container } = render(<MessageResponse>{'**bold** [web](https://example.com/path) [local](file:///tmp/private) [loopback](http://127.0.0.1/private) [script](javascript:alert(1)) ![remote](https://example.com/pixel.png) <img src="https://example.com/raw.png">'}</MessageResponse>);
    await waitFor(() => expect(screen.getByText("bold")).toBeTruthy());
    expect(container.querySelectorAll("a[href]")).toHaveLength(1);
    expect(container.querySelector("a")?.getAttribute("href")).toBe("https://example.com/path");
    expect(container.querySelector("img")).toBeNull();
    expect(container.innerHTML).not.toContain("javascript:");
  });
});

it("leaves session soft line breaks to the Markdown renderer without enabling goal line breaks", () => {
  const { container } = render(<MessageResponse>{"会话第一行\n会话第二行"}</MessageResponse>);
  expect(container.textContent).toContain("会话第一行");
  expect(container.textContent).toContain("会话第二行");
  expect(container.querySelector("br")).toBeNull();
});


it("renders Router note and evidence as Markdown while preserving literal product fields", () => {
  const { container } = render(<Answer routing id="router" copyText="raw" content={{ format: "fields", value: {
    domainNodeId: "**literal-domain**", taskType: "research", buddyId: "buddy:chosen",
    note: "## Router 说明\n\n- 先读 `contracts.ts`", evidence: ["**已核对** `types.ts`"],
  } }} />);
  expect(screen.getByRole("heading", { name: "Router 说明" })).toBeTruthy();
  expect(screen.getByText("**literal-domain**")).toBeTruthy();
  expect([...container.querySelectorAll("code")].map(node => node.textContent)).toEqual(["contracts.ts", "types.ts"]);
  expect(container.querySelector("[data-streamdown=strong]")?.textContent).toBe("已核对");
});
