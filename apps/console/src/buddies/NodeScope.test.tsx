import { cleanup, render, screen } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { localNode, remoteNode } from "../node-fixtures";
import type { ExecutionNode } from "../types";
import { NodeScope } from "./NodeScope";

afterEach(cleanup);

function makeNode(index: number, overrides: Partial<ExecutionNode> = {}): ExecutionNode {
  return {
    ...remoteNode,
    nodeId: `node-${index}`,
    nodeName: `runner-${index}`,
    userAlias: null,
    alias: `runner-${index}`,
    relayRoute: `hmb-node-${index}`,
    ...overrides,
  };
}

it("stays hidden when only one node exists", () => {
  const { container } = render(<NodeScope nodes={[localNode]} value={localNode.nodeId} onChange={vi.fn()} />);
  expect(container.firstChild).toBeNull();
});

it("shows enabled counts and original node name subtitle when aliased, and filters when more than six nodes exist", async () => {
  const aliased = makeNode(1, { nodeName: "win-box", userAlias: "GPU Lab", alias: "GPU Lab" });
  const nodes = [localNode, aliased, makeNode(2), makeNode(3), makeNode(4), makeNode(5), makeNode(6)];
  const counts = new Map<string, number>([[localNode.nodeId, 4], [aliased.nodeId, 0]]);
  const onChange = vi.fn();
  const user = userEvent.setup();
  render(<NodeScope nodes={nodes} value={localNode.nodeId} onChange={onChange} enabledCountByNode={counts} />);

  await user.click(screen.getByRole("button", { name: "执行节点范围: local" }));
  expect(screen.getByText("4 启用")).toBeTruthy();
  expect(screen.getByText(/原名 win-box/)).toBeTruthy();
  const search = screen.getByRole("searchbox", { name: "搜索节点" });
  await user.type(search, "win-box");
  expect(screen.getAllByRole("option")).toHaveLength(1);
  await user.keyboard("{ArrowDown}");
  expect(document.activeElement).toBe(screen.getByRole("option", { name: /GPU Lab/ }));
  await user.keyboard("{Enter}");
  expect(onChange).toHaveBeenCalledExactlyOnceWith(aliased.nodeId);
});
