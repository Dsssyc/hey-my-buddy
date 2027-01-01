import { act, cleanup, render, renderHook } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";
import { ApiError, type ConsoleApi } from "./api";
import { localNode, remoteNode } from "./node-fixtures";
import { buddies, snapshot } from "./buddies/roles.testing";
import { setPreference } from "./draft";
import { useEditor } from "./use-editor";

const otherNode = { ...remoteNode, nodeId: "second-remote", alias: "Linux lab" };
const [local] = buddies();
const remote = { ...local, buddyId: "remote", nodeId: remoteNode.nodeId, nodeAlias: remoteNode.alias, isLocal: false, enabled: false };
const other = { ...remote, buddyId: "other", nodeId: otherNode.nodeId, nodeAlias: otherNode.alias };
const state = snapshot({ extra: { buddies: [local, remote, other], executionNodes: [localNode, remoteNode, otherNode] } });

afterEach(cleanup);

it("retains the local alias and preference after a definite remote refusal and publishes them on the next save", async () => {
  const command = vi.fn()
    .mockRejectedValueOnce(new ApiError("NODE_OFFLINE", "Offline", { nodeId: remote.nodeId }))
    .mockResolvedValueOnce({ published: true });
  const { result } = renderHook(() => useEditor({ command } as unknown as ConsoleApi, state, async () => state, true, ""));

  act(() => result.current.update(draft => setPreference({
    ...draft, buddies: draft.buddies.map(buddy => buddy.buddyId === remote.buddyId ? { ...buddy, enabled: true, alias: "lab buddy" } : buddy),
  }, remote.buddyId, "prefer", "local preference")));
  await act(() => result.current.save());
  expect(result.current.error).toContain("Windows lab");
  expect(result.current.dirty).toBe(true);
  expect(result.current.view.buddies.find(buddy => buddy.buddyId === remote.buddyId)).toMatchObject({ enabled: false, alias: "lab buddy" });
  expect(result.current.view.preferences).toContainEqual(expect.objectContaining({ buddyId: "remote", mode: "prefer", note: "local preference" }));

  await act(() => result.current.save());
  expect(command).toHaveBeenLastCalledWith("user_policy_publish", expect.objectContaining({
    buddySettings: [{ buddyId: "remote", alias: "lab buddy" }],
    preferenceChanges: [{ buddyId: "remote", mode: "prefer", note: "local preference" }],
  }), "csrf");
  expect(result.current.draft).toBeNull();
});

it("adopts confirmed changes from the refresh and names the failed node on a partial receipt", async () => {
  const command = vi.fn(async () => ({ published: true, remoteResults: [
    { nodeId: remote.nodeId, status: "offline", error: { code: "NODE_OFFLINE", message: "Offline" } },
    { nodeId: other.nodeId, status: "confirmed", results: [] },
  ] }));
  const settled = { ...state, buddies: [local, { ...remote, alias: "saved locally" }, { ...other, enabled: true }] };
  const refresh = vi.fn(async () => settled);
  const { result, rerender } = renderHook(({ snapshot }) => useEditor({ command } as unknown as ConsoleApi, snapshot, refresh, true, ""),
    { initialProps: { snapshot: state } });
  act(() => result.current.update(draft => ({ ...draft, buddies: [local, { ...remote, enabled: true, alias: "saved locally" }, { ...other, enabled: true }] })));
  await act(() => result.current.save());
  rerender({ snapshot: settled });
  expect(result.current.draft).toBeNull();
  expect(result.current.notice).toBeNull();
  const { container } = render(<>{result.current.error}</>);
  expect(container.textContent).toContain("Windows lab");
  expect(container.textContent).not.toContain("Linux lab");
  expect(result.current.view.buddies).toEqual(settled.buddies);
});
