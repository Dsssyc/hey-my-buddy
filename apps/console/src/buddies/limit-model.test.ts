import { expect, it } from "vitest";
import { concurrencyGroup, localNode, remoteNode } from "../node-fixtures";
import type { GroupMember } from "../types";
import { describeConcurrencyGroup } from "./limit-model";

const codex: GroupMember = { nodeId: localNode.nodeId, nodeAlias: localNode.alias,
  harness: "codex", provider: "openai", model: "gpt", enabledEffortCount: 1 };
const remoteCodex = { ...codex, nodeId: remoteNode.nodeId, nodeAlias: remoteNode.alias };
const claude = { ...codex, harness: "claude", provider: "anthropic", model: "opus" };

it("classifies service and node scope independently of the harness list", () => {
  const describe = (...members: GroupMember[]) => describeConcurrencyGroup(concurrencyGroup("group", { members }));
  expect(describe().badge).toEqual({ kind: "empty" });
  expect(describe(codex).badge).toBeNull();
  expect(describe(codex, remoteCodex).badge).toEqual({ kind: "multiNode", nodes: 2 });
  expect(describe(codex, claude).badge).toEqual({ kind: "shared", count: 2 });
  expect(describe(codex, remoteCodex, claude).badge).toEqual({ kind: "multiNodeShared", nodes: 2, count: 3 });
  expect(describe(codex, remoteCodex, claude).harnesses).toEqual(["codex", "claude"]);
});
