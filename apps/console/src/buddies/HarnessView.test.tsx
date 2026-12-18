import { cleanup, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { useState } from "react";
import { afterEach, expect, it, vi } from "vitest";
import { createApi } from "../api";
import { TooltipProvider } from "../components/ui/tooltip";
import { localNode, remoteNode } from "../node-fixtures";
import { HarnessView } from "./HarnessView";
import { harness, snapshot } from "./harness.fixtures";
import { useHarnessActions } from "./use-harness-actions";

afterEach(cleanup);

it("confines executable path editing to the local node and hides remote paths", async () => {
  const local = harness({ harness: "codex", status: "ready", executable: "/synthetic/bin/codex", source: "path" });
  const remoteCodex = harness({
    harness: "codex", status: "ready", executable: null, command: null, manualPath: null, source: "registry",
  });
  const remoteZcode = harness({
    harness: "zcode", status: "missing", executable: null, command: null, manualPath: null, source: null,
    reason: { code: "harness.not-found", params: { operation: "probe" } },
    candidates: [
      { source: "common", status: "missing", reason: { code: "harness.not-found", params: { operation: "probe" } } },
      { source: "common", status: "missing", reason: { code: "harness.not-found", params: { operation: "probe" } } },
      { source: "path", status: "missing", reason: { code: "harness.not-found", params: { operation: "probe" } } },
    ],
  });
  const state = {
    ...snapshot([local]),
    executionNodes: [localNode, remoteNode],
    harnessesByNode: { [localNode.nodeId]: [local], [remoteNode.nodeId]: [remoteCodex, remoteZcode] },
  };
  const fetcher = vi.fn(async (_url: RequestInfo | URL, options?: RequestInit) => {
    const { operation, params } = JSON.parse(String(options?.body));
    return new Response(JSON.stringify({
      ok: true,
      result: operation === "capabilities"
        ? { harnesses: [remoteCodex, remoteZcode] }
        : { harness: { ...local, executable: params.path, manualPath: params.path } },
    }));
  });
  const api = createApi("/preview", fetcher);
  const refresh = vi.fn(async () => null);
  function Page() {
    const [nodeId, setNodeId] = useState<string | undefined>(localNode.nodeId);
    const actions = useHarnessActions({ snapshot: state, api, refresh, mutationsAvailable: true, sessionWritable: true });
    return <TooltipProvider><HarnessView actions={actions} active hidden={false}
      location={{ view: "harness" }} nodes={state.executionNodes} nodeId={nodeId} onNodeChange={setNodeId} /></TooltipProvider>;
  }
  const { container } = render(<Page />);
  const user = userEvent.setup();

  // Local node shows path and supports setting an explicit local executable path.
  expect(container.querySelector("[data-slot=harness-path]")?.textContent).toBe(local.executable);
  const localPane = screen.getByRole("group", { name: "Codex 设置" });
  await user.click(within(localPane).getByRole("button", { name: "指定路径" }));
  const dialog = screen.getByRole("dialog");
  const updatedPath = "/opt/tools/codex";
  await user.type(within(dialog).getByRole("textbox", { name: "可执行文件路径" }), updatedPath);
  await user.click(within(dialog).getByRole("button", { name: "保存并检测" }));
  expect(JSON.parse(String(fetcher.mock.calls[0][1]?.body))).toEqual({
    operation: "harness_set", params: { harness: "codex", path: updatedPath, nodeId: localNode.nodeId },
  });
  await waitFor(() => expect(container.querySelector("[data-slot=harness-path]")?.textContent).toBe(updatedPath));

  // Switch to remote node via scalable Popover selector.
  await user.click(screen.getByRole("button", { name: `执行节点范围: ${localNode.alias}` }));
  await user.click(screen.getByRole("option", { name: new RegExp(remoteNode.alias) }));

  // Remote node never renders path slots or the Set path button, and summarizes missing checks cleanly.
  expect(container.querySelector("[data-slot=harness-path]")).toBeNull();
  expect(screen.queryByRole("button", { name: "指定路径" })).toBeNull();
  expect(within(screen.getByRole("group", { name: "Codex 设置" })).getByText("registry")).toBeTruthy();
  const zcodePane = screen.getByRole("group", { name: "ZCode 设置" });
  expect(within(zcodePane).getByText("×2")).toBeTruthy();
  expect(within(zcodePane).queryByText("未记录路径")).toBeNull();

  // Remote check-all still works cleanly.
  await user.click(screen.getByRole("button", { name: "全部检测" }));
  await waitFor(() => expect(refresh).toHaveBeenCalledTimes(2));
  expect(JSON.parse(String(fetcher.mock.calls[1][1]?.body))).toEqual({
    operation: "capabilities", params: { refresh: true, nodeId: remoteNode.nodeId },
  });
});
