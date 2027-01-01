import type { SessionBlock } from "./blocks";
import type { JsonValue, SessionPage, ToolUpdate } from "./types";
import type { TFunction } from "i18next";

const blackboardActions = ["checkpoint", "answer_inquiry", "finish_turn", "prior_sessions", "list_session_entries", "read_session_entry"] as const;

export type ToolBlock = Extract<SessionBlock, { type: "tool" }>;
export type MessageBlock = Extract<SessionBlock, { type: "message" }>;
export type ToolKind = NonNullable<ToolUpdate["kind"]>;
export type CallGroup = { type: "calls"; key: string; items: (ToolBlock | MessageBlock)[]; counts: Partial<Record<ToolKind, number>>; failed: number };
export type SessionRow = CallGroup | { type: "tool"; key: string; tool: ToolBlock; markers: MessageBlock[] }
  | { type: "blackboard"; key: string; action: (typeof blackboardActions)[number]; tool: ToolBlock }
  | { type: "answer"; key: string; content: AnswerContent; copyText: string }
  | { type: "task" | "note" | "reasoning" | "marker"; key: string; message: MessageBlock }
  | Extract<SessionBlock, { type: "plan" }>;

export type AnswerContent = { format: "markdown"; text: string } | { format: "fields"; value: JsonValue };

/** A reconstructed model message is the boundary for classifying JSON versus prose. */
export function answerContent(text: string): AnswerContent {
  try { return { format: "fields", value: JSON.parse(text) as JsonValue }; }
  catch { return { format: "markdown", text }; }
}
function structuredOutcome(block: SessionBlock): JsonValue | undefined {
  return block.type === "tool" && block.update.title === "StructuredOutput" ? toolInput(block.update).outcome as JsonValue | undefined : undefined;
}
function jsonObject(value: JsonValue | undefined): { [key: string]: JsonValue } | undefined {
  if (typeof value === "string") {
    try { value = JSON.parse(value) as JsonValue; }
    catch { return undefined; }
  }
  return value !== null && typeof value === "object" && !Array.isArray(value) ? value : undefined;
}
function submissionReply(raw: ToolUpdate["rawOutput"]): "accepted" | "rejected" | undefined {
  const envelope = jsonObject(raw);
  const result = envelope?.result ?? envelope?.output ?? raw;
  const wrapper = jsonObject(result);
  if (wrapper?.success === false || wrapper?.isError === true || wrapper?.is_error === true) return "rejected";
  const content = wrapper?.contentItems ?? wrapper?.content ?? result;
  let body = content;
  if (Array.isArray(content)) {
    if (content.length !== 1) return undefined;
    const item = jsonObject(content[0]);
    if (item?.type !== "text" && item?.type !== "inputText") return undefined;
    body = item.text;
  }
  if (typeof body === "string" && (body.startsWith("Error: ") || body.startsWith("MCP tool returned an error:\n"))) return "rejected";
  const response = jsonObject(body)?.response;
  if (response === null || typeof response !== "object" || Array.isArray(response)) return undefined;
  if ("error" in response) return "rejected";
  const { data } = response;
  if (data !== null && typeof data === "object" && !Array.isArray(data) && data.accepted === true) return "accepted";
}
export function markerBody(message: MessageBlock): string {
  const text = message.update.content.text;
  const prefix = `[${message.update._meta?.nativeType}]`;
  return text.startsWith(prefix + "\n") || text.startsWith(prefix + "\r\n") ? text.slice(prefix.length).replace(/^\r?\n/, "") : text;
}
export function markerName(nativeType: string | undefined, t: TFunction<"taskDetail">): string {
  if (nativeType === "subAgentActivity" || nativeType === "contextCompaction") return t(`sessionView.markers.${nativeType}`);
  if (nativeType === "turn/diff/updated") return t("sessionView.turnChanges");
  return t("sessionView.nativeMarker", { type: nativeType ?? t("unknown") });
}

export function blackboardAction(title = "") {
  return blackboardActions.find(action => title.endsWith(`hey_my_buddy_${action}`));
}
export function typeOnlyMarker(block: MessageBlock): boolean {
  const text = block.update.content.text.trim();
  return !!block.update._meta?.marker && (!text || text === block.update._meta.nativeType || /^\[[^\]\n]+\]$/.test(text));
}
/** View-only grouping: activity markers do not interrupt adjacent calls; real prose does. */
export function sessionRows(blocks: SessionBlock[], acceptedDecision?: SessionPage["acceptedDecision"], sessionState?: SessionPage["state"]): SessionRow[] {
  const rows: SessionRow[] = [];
  const rejected = new Set<ToolBlock>();
  let submission = acceptedDecision;
  let sawSubmission = false;
  for (const block of blocks) {
    if (block.type !== "tool" || !/(^|[_ ])submit_decision$/.test(block.update.title ?? "")) continue;
    sawSubmission = true;
    const reply = submissionReply(block.update.rawOutput);
    if (reply === "rejected") rejected.add(block);
    if (!submission && sessionState === "running" && block.update.status !== "failed" && reply === "accepted") {
      const input = jsonObject(block.update.rawInput);
      const decision = input && "arguments" in input ? jsonObject(input.arguments)
        : input && "Arguments" in input ? jsonObject(input.Arguments) : input;
      if (decision) submission = { callId: block.update.toolCallId, decision };
    }
  }
  let answer: SessionBlock | undefined;
  if (!submission && !sawSubmission) {
    const reversed = [...blocks].reverse();
    const structured = reversed.find(block => structuredOutcome(block) !== undefined);
    const lastAction = reversed.find(block => block.type === "tool" ? !blackboardAction(block.update.title)
      : block.type === "message" && block.update.sessionUpdate === "agent_message_chunk" && !block.update._meta?.marker);
    answer = structured ?? (lastAction?.type === "message" ? lastAction : undefined);
  }
  let group: CallGroup | null = null;
  const flush = () => {
    if (!group) return;
    const tools = group.items.filter(item => item.type === "tool");
    rows.push(tools.length === 1 ? { type: "tool", key: tools[0].key, tool: tools[0], markers: group.items.filter(item => item.type === "message") } : group);
    group = null;
  };
  for (const block of blocks) {
    if (submission && block.type === "tool" && block.update.toolCallId === submission.callId) {
      flush();
      rows.push({ type: "answer", key: block.key, content: { format: "fields", value: submission.decision },
        copyText: JSON.stringify(submission.decision, null, 2) });
      continue;
    }
    if (block === answer) {
      flush();
      const outcome = structuredOutcome(block);
      const text = block.type === "message" ? block.update.content.text : JSON.stringify(outcome, null, 2);
      rows.push({ type: "answer", key: block.key, content: outcome === undefined ? answerContent(text) : { format: "fields", value: outcome }, copyText: text });
      continue;
    }
    if ((block.type === "tool" && !blackboardAction(block.update.title)) || (block.type === "message" && typeOnlyMarker(block))) {
      group ??= { type: "calls", key: `calls:${block.key}`, items: [], counts: {}, failed: 0 };
      if (block.type === "tool") {
        const update = rejected.has(block) ? { ...block.update, status: "failed" as const } : block.update;
        group.items.push(update === block.update ? block : { ...block, update });
        const kind = block.update.kind ?? "other";
        group.counts[kind] = (group.counts[kind] ?? 0) + 1;
        if (update.status === "failed") group.failed++;
      } else group.items.push(block);
      continue;
    }
    flush();
    if (block.type === "tool") rows.push({ type: "blackboard", key: block.key, action: blackboardAction(block.update.title)!, tool: block });
    else if (block.type === "plan") rows.push(block);
    else rows.push({ type: block.update._meta?.marker ? "marker" : block.update.sessionUpdate === "user_message_chunk" ? "task"
      : block.update.sessionUpdate === "agent_thought_chunk" ? "reasoning" : "note", key: block.key, message: block });
  }
  flush();
  return rows;
}

/** Inputs are already JSON at the session HTTP boundary. No schema validation belongs here. */
export function toolInput(tool: ToolUpdate): Record<string, unknown> {
  return tool.rawInput !== null && typeof tool.rawInput === "object" && !Array.isArray(tool.rawInput) ? tool.rawInput : tool.rawInput === undefined ? {} : { input: tool.rawInput };
}
export function displayPath(path: string, checkoutRoot: string): string {
  const root = checkoutRoot.replace(/[\\/]+$/, "");
  if (root && (path === root || path.startsWith(root + "/") || path.startsWith(root + "\\"))) return path.slice(root.length + 1) || ".";
  return path.replace(/^\/Users\/[^/]+(?=\/|$)|^\/home\/[^/]+(?=\/|$)|^[A-Za-z]:\\Users\\[^\\]+(?=\\|$)/, "~");
}
export function unwrappedCommand(command: string): string {
  const shell = command.match(/^(?:\S*\/)?(?:bash|zsh|sh)\s+-(?:l?c|cl)\s+(['"])([\s\S]*)\1$/);
  return shell ? shell[2].replace(/'\\''/g, "'") : command;
}
export function commandFirstLine(command: string): string {
  return unwrappedCommand(command).split(/\r?\n/, 1)[0];
}
export function groupStatus(group: CallGroup): ToolUpdate["status"] {
  const statuses = group.items.flatMap(item => item.type === "tool" ? [item.update.status] : []);
  if (statuses.includes("in_progress")) return "in_progress";
  if (statuses.includes("failed")) return "failed";
  if (statuses.includes("pending")) return "pending";
  return statuses.length && statuses.every(status => status === "completed") ? "completed" : undefined;
}
export function toolObject(tool: ToolUpdate, checkoutRoot: string, quote: (pattern: string) => string): string | undefined {
  const input = toolInput(tool);
  const text = (key: string) => typeof input[key] === "string" ? input[key] as string : undefined;
  switch (tool.kind) {
    case "read": case "edit": case "delete": case "move": {
      const path = text("file_path") ?? text("path") ?? text("notebook_path");
      if (path) return displayPath(path, checkoutRoot);
      break;
    }
    case "execute": if (text("command")) return commandFirstLine(text("command")!); break;
    case "search": if (text("pattern")) return [quote(text("pattern")!), text("glob")].filter(Boolean).join(" "); break;
    case "fetch": if (text("url")) return text("url"); break;
  }
  return tool.locations?.[0] ? displayPath(tool.locations[0].path, checkoutRoot) : tool.title;
}

export function taskExcerpt(task: string): { title: string; opening: string } {
  const [title = "", ...rest] = task.trim().split(/\r?\n/);
  return { title: title.replace(/^#+\s*/, ""), opening: rest.filter(line => line.trim()).slice(0, 2).join("\n") };
}
