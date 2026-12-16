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

it("reads and changes harness health on the selected node", async () => {
  const local = harness({ harness: "codex", status: "ready", executable: "/synthetic/bin/codex" });
  const remote = harness({ harness: "codex", status: "ready", executable: "C:/synthetic/codex.exe" });
  const state = { ...snapshot([local]), executionNodes: [localNode, remoteNode],
    harnessesByNode: { [localNode.nodeId]: [local], [remoteNode.nodeId]: [remote] } };
  const fetcher = vi.fn(async (_url: RequestInfo | URL, options?: RequestInit) => {
    const { operation, params } = JSON.parse(String(options?.body));
    return new Response(JSON.stringify({ ok: true, result: operation === "capabilities"
      ? { harnesses: [remote] } : { harness: { ...remote, executable: params.path, manualPath: params.path } } }));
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
  const path = () => container.querySelector("[data-slot=harness-path]")?.textContent;
  expect(path()).toBe(local.executable);
  await user.click(screen.getByRole("button", { name: remoteNode.alias }));
  expect(path()).toBe(remote.executable);
  await user.click(screen.getByRole("button", { name: "全部检测" }));
  await waitFor(() => expect(refresh).toHaveBeenCalledOnce());
  expect(JSON.parse(String(fetcher.mock.calls[0][1]?.body))).toEqual({
    operation: "capabilities", params: { refresh: true, nodeId: remoteNode.nodeId },
  });
  const harnessPane = screen.getByRole("group", { name: "Codex 设置" });
  await user.click(within(harnessPane).getByRole("button", { name: /路径/ }));
  const dialog = screen.getByRole("dialog");
  const updatedPath = "C:/tools/codex.exe";
  await user.type(within(dialog).getByRole("textbox", { name: "可执行文件路径" }), updatedPath);
  await user.click(within(dialog).getByRole("button", { name: "保存并检测" }));
  expect(JSON.parse(String(fetcher.mock.calls[1][1]?.body))).toEqual({
    operation: "harness_set", params: { harness: "codex", path: updatedPath, nodeId: remoteNode.nodeId },
  });
  await waitFor(() => expect(path()).toBe(updatedPath));
  await user.click(screen.getByRole("button", { name: localNode.alias }));
  expect(path()).toBe(local.executable);
});
