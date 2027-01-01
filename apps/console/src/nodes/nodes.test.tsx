import { act, cleanup, fireEvent, render, renderHook, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { ApiError, createApi, type ConsoleApi } from "../api";
import { localNode, remoteNode } from "../node-fixtures";
import { TooltipProvider } from "../components/ui/tooltip";
import { snapshot } from "../buddies/roles.testing";
import { MeshCanvas } from "./MeshCanvas";
import { NodesView } from "./NodesView";
import { LOCAL, NODE_SIZES, bridgeNodeId, cardSize, initialPositions, type Card } from "./layout";
import { emptyLive, liveMesh } from "./nodes.fixtures";
import { useNodesLive } from "./use-nodes-live";
import type { NodesLive, PairingDirection } from "./types";
import { parsePairingLinkPreview } from "./pairing-link";

const remote = { ...remoteNode, accountScope: "shared" } as const;
const localCard = { id: LOCAL, kind: "local", title: "Workshop", subtitle: "macOS / ARM64", tag: "本机" } as const;

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.useRealTimers();
  sessionStorage.clear();
});

function open(live: NodesLive, command = vi.fn<ConsoleApi["command"]>()) {
  const refreshLive = vi.fn(async () => {});
  const refreshSnapshot = vi.fn(async () => {});
  const view = (current: NodesLive) => <TooltipProvider>
    <NodesView api={{ command } as unknown as ConsoleApi} snapshot={snapshot({ extra: { executionNodes: [localNode, remote] } })}
      active writable live={current} readError={null} refreshLive={refreshLive} refreshSnapshot={refreshSnapshot} onExpired={vi.fn()} />
  </TooltipProvider>;
  const { rerender, unmount } = render(view(live));
  return { command, refreshLive, refreshSnapshot, unmount, show: (current: NodesLive) => rerender(view(current)), inspector: screen.getByRole("complementary", { name: "节点检查器" }) };
}

it("accepts the directed Mesh topology and rejects retired pairing fields or added secret fields", async () => {
  const fixture = structuredClone(liveMesh);
  const fetcher = vi.fn(async () => Response.json(fixture)) as typeof fetch;
  const api = createApi("/fixture", fetcher);
  const controller = new AbortController();
  expect(await api.nodesLive(controller.signal)).toEqual(liveMesh);
  expect(fetcher).toHaveBeenCalledWith("/fixture/api/nodes/live", expect.objectContaining({ cache: "no-store", signal: controller.signal }));
  fixture.activeInvites = [{ inviteId: "link", bridgeId: "bridge", direction: "one-way", expiresAt: 2_000_000_000 }];
  fixture.authRevokedNodeIds = [remote.nodeId];
  expect((await api.nodesLive()).authRevokedNodeIds).toEqual([remote.nodeId]);
  Object.assign(fixture.activeInvites[0]!, { inviteSecret: "secret" });
  await expect(api.nodesLive()).rejects.toMatchObject({ code: "INVALID_RESPONSE" });
  Reflect.deleteProperty(fixture.activeInvites[0]!, "inviteSecret");
  Object.assign(fixture, { discoveredPeers: [] });
  await expect(api.nodesLive()).rejects.toMatchObject({ code: "INVALID_RESPONSE" });
  Reflect.deleteProperty(fixture, "discoveredPeers");
  Object.assign(fixture.bridges[0]!.peers[0]!, { token: "secret" });
  await expect(api.nodesLive()).rejects.toMatchObject({ code: "INVALID_RESPONSE" });
  Reflect.deleteProperty(fixture.bridges[0]!.peers[0]!, "token");
  fixture.c4.available = false;
  Reflect.deleteProperty(fixture.inboundExecutions[0], "ledgerId");
  await expect(api.nodesLive()).rejects.toMatchObject({ code: "INVALID_RESPONSE" });
});

it("polls the active topology, pauses in a hidden document and immediately retries on return", async () => {
  vi.useFakeTimers();
  const visible = vi.spyOn(document, "visibilityState", "get").mockReturnValue("visible");
  const api = { nodesLive: vi.fn(async () => emptyLive) };
  const { result, rerender } = renderHook(({ active }) => useNodesLive(api, active, false), { initialProps: { active: true } });
  await act(async () => { await vi.advanceTimersByTimeAsync(2500); });
  expect(api.nodesLive).toHaveBeenCalledTimes(2);
  act(() => { visible.mockReturnValue("hidden"); fireEvent(document, new Event("visibilitychange")); });
  await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
  expect(api.nodesLive).toHaveBeenCalledTimes(2);
  act(() => { visible.mockReturnValue("visible"); fireEvent(document, new Event("visibilitychange")); });
  await act(async () => { await vi.advanceTimersByTimeAsync(0); });
  expect(api.nodesLive).toHaveBeenCalledTimes(3);
  rerender({ active: false });
  await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
  expect(api.nodesLive).toHaveBeenCalledTimes(3);
  await act(async () => { await result.current.refresh(); });
  expect(api.nodesLive).toHaveBeenCalledTimes(4);
});

it("exposes link-only Bridge onboarding and keyboard selection for ghost targets without manual inputs", async () => {
  const { inspector, command, refreshLive } = open(emptyLive);
  const user = userEvent.setup();
  await user.click(within(inspector).getByRole("button", { name: "配置桥接" }));
  expect(within(inspector).getByRole("heading", { name: "配置桥接" })).toBeTruthy();
  expect(within(inspector).queryByLabelText("桥接器令牌")).toBeNull();
  expect(within(inspector).queryByRole("textbox", { name: "桥接器地址" })).toBeNull();
  const addLink = "hmb-bridge://c3ludGhldGlj";
  await user.type(within(inspector).getByRole("textbox", { name: "桥接链接" }), addLink);
  await user.click(within(inspector).getByRole("button", { name: "添加桥接器" }));
  expect(command).toHaveBeenCalledWith("mesh_configure", { action: "add", bridgeLink: addLink }, "csrf");
  await waitFor(() => expect(refreshLive).toHaveBeenCalledOnce());
  const ghost = document.querySelector<HTMLElement>('[data-mesh-target="join"]')!;
  fireEvent.keyDown(ghost, { key: " " });
  expect(within(inspector).getByRole("textbox", { name: "组网链接" })).toBe(document.activeElement);
});

const seed = "iroh://" + "5".repeat(64);
const sourceId = "00000000-0000-4000-8000-000000000053";
const pairingPayload = {
  v: 1, nodeId: sourceId, boardId: "00000000-0000-4000-8000-000000000057", nodeName: "远端 · Lab",
  pairRoute: `hmb-pair-${sourceId}`, seedUrl: seed, inviteId: "00000000-0000-4000-8000-000000000061",
  inviteSecret: "e".repeat(64),
};
const canonical = (value: unknown): unknown => Array.isArray(value) ? value.map(canonical)
  : value !== null && typeof value === "object"
    ? Object.fromEntries(Object.keys(value as Record<string, unknown>).sort().map(key => [key, canonical((value as Record<string, unknown>)[key])]))
    : value;
const encodePairing = (payload: object) => `hmb-pair://${Buffer.from(JSON.stringify(canonical(payload))).toString("base64url")}`;

it("extracts only preview fields from a UTF-8 pairing link and rejects malformed payloads", () => {
  const mesh = { v: 1, bridge: "https://relay.example", bridgeToken: "token", clusterSecret: "f".repeat(64), seeds: [seed] };
  const bridged = encodePairing({ ...pairingPayload, direction: "bidirectional", mesh });
  expect(parsePairingLinkPreview(`  ${bridged}  `)).toEqual({ nodeName: "远端 · Lab", direction: "bidirectional", hasMesh: true });
  expect(parsePairingLinkPreview(encodePairing({ ...pairingPayload, direction: "one-way" })))
    .toEqual({ nodeName: "远端 · Lab", direction: "one-way", hasMesh: false });
  const nonCanonical = `hmb-pair://${Buffer.from(JSON.stringify({ ...pairingPayload, direction: "one-way" })).toString("base64url")}`;
  for (const malformed of [
    "hmb-pair://a", "hmb-pair://!!!!", "hmb-mesh://c3ludGhldGlj", nonCanonical,
    encodePairing(pairingPayload), encodePairing({ ...pairingPayload, direction: false }),
    encodePairing({ ...pairingPayload, direction: "one-way", mesh: null }),
    encodePairing({ ...pairingPayload, direction: "one-way", mesh: { ...mesh, bridge: "http://relay.example" } }),
    encodePairing({ ...pairingPayload, direction: "one-way", mesh: { ...mesh, seeds: [seed, seed] } }),
    encodePairing({ ...pairingPayload, direction: "one-way", nodeName: "a".repeat(129) }),
    encodePairing({ ...pairingPayload, direction: "one-way", pairRoute: "wrong-route" }),
  ]) expect(parsePairingLinkPreview(malformed)).toBeNull();
});

it("previews the sender’s direction locally and submits only the pairing link", async () => {
  const command = vi.fn<ConsoleApi["command"]>().mockResolvedValue({
    requestId: "pairing", status: "complete",
    peer: { nodeId: remote.nodeId, nodeName: remote.nodeName, boardId: remote.peerBoardId,
      platform: remote.platform, arch: remote.arch, contractVersion: "0.86.0", relayRoute: remote.relayRoute },
  });
  const { inspector, refreshLive } = open(emptyLive, command);
  const user = userEvent.setup();
  fireEvent.keyDown(document.querySelector('[data-mesh-target="join"]')!, { key: "Enter" });
  const input = within(inspector).getByRole("textbox", { name: "组网链接" });
  fireEvent.change(input, { target: { value: "hmb-mesh://c3ludGhldGlj" } });
  const join = within(inspector).getByRole("button", { name: "加入并连接" });
  await user.click(join);
  expect(command).not.toHaveBeenCalled();
  expect(within(inspector).getByRole("alert").textContent).toContain("hmb-pair://");

  const link = encodePairing({ ...pairingPayload, direction: "one-way" });
  fireEvent.change(input, { target: { value: link } });
  expect(within(inspector).getByText("远端 · Lab")).toBeTruthy();
  expect(within(inspector).getByText("单向（仅接受对方派发）")).toBeTruthy();
  expect(within(inspector).queryByRole("radio")).toBeNull();
  expect(command).not.toHaveBeenCalled();
  expect(refreshLive).not.toHaveBeenCalled();
  await user.click(join);
  expect(command).toHaveBeenCalledExactlyOnceWith("mesh_pair", { target: link }, "csrf");
  expect(refreshLive).toHaveBeenCalledOnce();

  command.mockRejectedValueOnce(new ApiError("PAIRING_CONFLICT", "This pairing conflicts with an existing node or Bridge binding."));
  fireEvent.change(input, { target: { value: encodePairing({ ...pairingPayload, direction: "bidirectional" }) } });
  expect(within(inspector).getByText("双向互派")).toBeTruthy();
  await user.click(join);
  expect(within(inspector).getByRole("alert").textContent).toBe("此连接与现有节点或桥接器绑定冲突。");
  command.mockRejectedValueOnce(new ApiError("PAIRING_INVITE_EXPIRED", "Link expired"));
  await user.click(join);
  expect(within(inspector).getByRole("alert").textContent).toBe("此组网链接已失效，请从发起设备生成新链接。");
});

it("focuses the device-link section without side effects, orders local sections cleanly, links to local models, hides stopped history, and confirms inbound stop", async () => {
  const user = userEvent.setup();
  const command = vi.fn<ConsoleApi["command"]>().mockResolvedValue({ accepted: true });
  const withStopped: NodesLive = {
    ...liveMesh,
    inboundExecutions: [
      ...liveMesh.inboundExecutions,
      {
        ...liveMesh.inboundExecutions[0]!,
        attemptId: "finished-attempt",
        status: "archived",
        stopped: true,
        displayModel: "finished-model",
      },
    ],
  };
  const { inspector } = open(withStopped, command);
  const headings = [...inspector.querySelectorAll("h3")].map(el => el.textContent);
  expect(headings).toEqual(["节点详情", "接入设备"]);
  expect(inspector.querySelector("header")?.textContent).not.toContain("本机执行节点");
  expect(within(inspector).getByRole("tab", { name: "当前入站 1" }).getAttribute("aria-selected")).toBe("true");
  const peersTab = within(inspector).getByRole("tab", { name: "入站设备 1" });
  const manageLink = within(inspector).getByRole("link", { name: /管理此节点的 Buddy/ });
  expect(manageLink.getAttribute("href")).toBe(`#buddies/models/node/${encodeURIComponent(localNode.nodeId)}`);
  expect(inspector.textContent).not.toContain("finished-model");
  expect(within(inspector).queryByRole("checkbox")).toBeNull();
  const bridge = document.querySelector<HTMLElement>(`[data-bridge-id="${liveMesh.bridges[0]!.bridgeId}"]`)!;
  expect(bridge.getAttribute("data-bridge-activity")).toBe("standby");

  await user.click(screen.getByRole("button", { name: "接入设备" }));
  expect(command).not.toHaveBeenCalled();
  const generate = within(inspector).getByRole("button", { name: "生成组网链接" });
  expect(generate).toBe(document.activeElement);

  await user.click(within(inspector).getByRole("button", { name: "停止执行" }));
  const dialog = screen.getByRole("dialog", { name: "停止本次入站执行？" });
  expect(command).not.toHaveBeenCalled();
  await user.click(within(dialog).getByRole("button", { name: "停止执行" }));
  expect(command).toHaveBeenLastCalledWith("inbound_stop", { boardId: remote.peerBoardId, nodeId: localNode.nodeId,
    taskId: "task", attemptId: "attempt", generation: 3, ledgerId: "ledger" }, "csrf");

  await user.click(peersTab);
  await user.click(within(inspector).getByRole("button", { name: "撤销入站" }));
  const revokeDialog = screen.getByRole("dialog", { name: "撤销此设备的入站授权？" });
  expect(revokeDialog.textContent).toContain("立即停止对方在本机的活跃入站任务");
  expect(revokeDialog.textContent).toContain("向对方派发任务的能力（如有）会保留");
  await user.click(within(revokeDialog).getByRole("button", { name: "撤销入站" }));
  expect(command).toHaveBeenLastCalledWith("inbound_revoke", { boardId: remote.peerBoardId }, "csrf");
});

it("replaces a bridge’s active link, shows the server countdown, and clears the cache on expiration", async () => {
  vi.useFakeTimers();
  vi.setSystemTime(new Date("2026-12-24T08:00:00Z"));
  const expiresAt = Math.floor(Date.now() / 1000) + 600;
  let server = liveMesh;
  const command = vi.fn<ConsoleApi["command"]>().mockImplementation(async (_operation, params) => {
    const { direction } = params as { direction: PairingDirection };
    const link = encodePairing({ ...pairingPayload, direction });
    const metadata = { inviteId: direction, bridgeId: liveMesh.bridges[0]!.bridgeId, direction, expiresAt };
    server = { ...liveMesh, activeInvites: [metadata] };
    return { ...metadata, link };
  });
  const view = open(server, command);
  view.refreshLive.mockImplementation(async () => view.show(server));
  const inspector = within(view.inspector);
  const direction = view.inspector.querySelector('[data-slot="pairing-direction"]')!;
  expect(direction.getAttribute("data-direction")).toBe("one-way");
  expect(inspector.getByText("单向派发")).toBeTruthy();
  const switchDirection = inspector.getByRole("button", { name: "切换协作方向" });
  expect(switchDirection.getAttribute("aria-pressed")).toBe("false");
  const generate = inspector.getByRole("button", { name: "生成组网链接" });
  await act(async () => { fireEvent.click(generate); });
  expect(command).toHaveBeenLastCalledWith("mesh_invite", { bridgeId: liveMesh.bridges[0]!.bridgeId, direction: "one-way" }, "csrf");
  expect(inspector.getByRole("timer").textContent).toBe("10:00");
  expect(inspector.getByText("单次有效，10 分钟后自动过期，链接含当前桥接配置。").classList).toContain("text-hand");
  await act(async () => { await vi.advanceTimersByTimeAsync(1_000); });
  expect(inspector.getByRole("timer").textContent).toBe("09:59");

  fireEvent.click(switchDirection);
  expect(direction.getAttribute("data-direction")).toBe("bidirectional");
  expect(switchDirection.getAttribute("aria-pressed")).toBe("true");
  expect(inspector.getByText("双向互派")).toBeTruthy();
  await act(async () => { fireEvent.click(generate); });
  expect(command).toHaveBeenLastCalledWith("mesh_invite", { bridgeId: liveMesh.bridges[0]!.bridgeId, direction: "bidirectional" }, "csrf");
  expect(inspector.getAllByRole("timer")).toHaveLength(1);
  expect(inspector.getByRole("textbox", { name: "组网链接" })).toHaveProperty("value", encodePairing({ ...pairingPayload, direction: "bidirectional" }));
  expect(sessionStorage.getItem(`hmb:mesh-links:${server.boardId}`)).not.toContain('"inviteId":"one-way"');

  view.refreshLive.mockClear();
  // Keep the final server record in this snapshot to ensure the timer hides it and refreshes just once.
  await act(async () => { await vi.advanceTimersByTimeAsync(598_000); });
  expect(inspector.getByRole("timer").textContent).toBe("00:01");
  await act(async () => { await vi.advanceTimersByTimeAsync(1_000); });
  expect(inspector.queryByRole("timer")).toBeNull();
  expect(inspector.queryByRole("textbox", { name: "组网链接" })).toBeNull();
  expect(sessionStorage.length).toBe(0);
  await act(async () => { await vi.advanceTimersByTimeAsync(2_000); });
  expect(view.refreshLive).toHaveBeenCalledOnce();
});

it("retains a pairing link across a same-tab reload, removes consumed links, and closes a link from another tab", async () => {
  const user = userEvent.setup();
  const metadata = {
    inviteId: "pending", bridgeId: liveMesh.bridges[0]!.bridgeId, direction: "one-way", expiresAt: Math.floor(Date.now() / 1000) + 600,
  } as const;
  const link = encodePairing({ ...pairingPayload, direction: "one-way" });
  const command = vi.fn<ConsoleApi["command"]>().mockResolvedValueOnce({ ...metadata, link });
  const server = { ...liveMesh, activeInvites: [metadata] };
  const view = open(liveMesh, command);
  view.refreshLive.mockImplementation(async () => view.show(server));
  await user.click(within(view.inspector).getByRole("button", { name: "生成组网链接" }));
  await waitFor(() => expect(within(view.inspector).getByRole("textbox", { name: "组网链接" })).toHaveProperty("value", link));
  view.unmount();

  const reloaded = open(server, command);
  expect(within(reloaded.inspector).getByRole("textbox", { name: "组网链接" })).toHaveProperty("value", link);
  reloaded.show({ ...liveMesh, boardId: "another-board", activeInvites: [metadata] });
  expect(within(reloaded.inspector).queryByRole("textbox", { name: "组网链接" })).toBeNull();
  expect(sessionStorage.getItem(`hmb:mesh-links:${server.boardId}`)).toContain(link);
  reloaded.show(server);
  reloaded.show(liveMesh);
  expect(within(reloaded.inspector).queryByRole("timer")).toBeNull();
  expect(sessionStorage.getItem(`hmb:mesh-links:${server.boardId}`)).toBeNull();
  reloaded.unmount();

  const otherTab = open({ ...server, activeInvites: [{ ...metadata, inviteId: "elsewhere" }] }, command);
  const inspector = within(otherTab.inspector);
  expect(inspector.getByText(/已有生效的组网链接/)).toBeTruthy();
  expect(inspector.queryByRole("textbox", { name: "组网链接" })).toBeNull();
  expect(inspector.getByRole("timer").textContent).toMatch(/^0?\d:\d{2}$|^10:00$/);
  otherTab.refreshLive.mockImplementation(async () => otherTab.show(liveMesh));
  command.mockResolvedValueOnce({ revoked: true, inviteId: "elsewhere" });
  await user.click(inspector.getByRole("button", { name: "关闭链接" }));
  expect(command).toHaveBeenLastCalledWith("mesh_invite_revoke", { inviteId: "elsewhere" }, "csrf");
  expect(otherTab.refreshLive).toHaveBeenCalledOnce();
  expect(inspector.queryByRole("timer")).toBeNull();
});

it("derives a remote direction from active inbound identity and distinguishes revoked access from offline", async () => {
  const user = userEvent.setup();
  const view = open(liveMesh);
  const card = () => screen.getByRole("button", { name: /Windows lab/ });
  await user.click(card());
  const inspector = within(view.inspector);
  expect(inspector.getByText("协作方向")).toBeTruthy();
  expect(inspector.getByText("双向互派")).toBeTruthy();
  const peer = liveMesh.inboundPeers[0]!;
  view.show({ ...liveMesh, inboundPeers: [{ ...peer, boardId: "old-board-id" }] });
  expect(inspector.getByText("双向互派")).toBeTruthy();
  view.show({ ...liveMesh, inboundPeers: [{ ...peer, peerNodeId: null }] });
  expect(inspector.getByText("双向互派")).toBeTruthy();
  view.show({ ...liveMesh, authRevokedNodeIds: [remote.nodeId] });
  expect(inspector.getByText("出站已撤销 · 保留入站")).toBeTruthy();
  view.show({ ...liveMesh, authRevokedNodeIds: [remote.nodeId],
    inboundPeers: [{ ...peer, state: "draining-revoked" }] });
  expect(inspector.getByText("出站授权已撤销")).toBeTruthy();
  expect(card().getAttribute("data-mesh-kind")).toBe("auth-revoked");
  expect(card().textContent).toContain("对端已撤销授权");
  expect(inspector.getByText("对端已撤销授权").getAttribute("data-mesh-kind")).toBe("auth-revoked");
  expect(inspector.getByText(/请先点击右上角「解绑」/)).toBeTruthy();
  expect(inspector.getByRole("button", { name: "解绑" })).toBeTruthy();
  view.show(liveMesh);
  expect(card().getAttribute("data-mesh-kind")).toBe("p2p");
  expect(inspector.queryByText("对端已撤销授权")).toBeNull();
});

it.each([true, false])("previews affected model services before leaving shared concurrency (split=%s) and places unbind in header", async splitExisting => {
  const command = vi.fn(async () => ({ nodeId: remote.nodeId, accountScope: "separate", currentAccountScope: "shared",
    preview: true, splitExisting: false, affectedMembers: [{ harness: "codex", provider: "openai", model: "gpt-5-codex",
      currentGroupId: "codex", currentGroupName: "Subscription", currentLimit: 3, enabledEffortCount: 1 }],
  })) as unknown as ReturnType<typeof vi.fn<ConsoleApi["command"]>>;
  const { inspector, refreshLive, refreshSnapshot } = open(liveMesh, command);
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: /Windows lab/ }));
  expect([...inspector.querySelectorAll("h3")].map(el => el.textContent)).toEqual(["节点详情", "默认并发"]);
  expect([...inspector.querySelectorAll("dt")].slice(0, 4).map(el => el.textContent)).toEqual(["原名", "别名", "标识", "平台"]);
  const header = inspector.querySelector("header") as HTMLElement;
  expect(header.textContent).not.toContain("已连接远端节点");
  expect(header.textContent).toContain("P2P 直连");
  expect(within(header).getByRole("button", { name: "解绑" })).toBeTruthy();

  const shareBox = within(inspector).getByRole("checkbox", { name: "默认并入共享并发组" });
  expect(shareBox.getAttribute("aria-checked")).toBe("true");
  await user.click(shareBox);
  const dialog = await screen.findByRole("dialog", { name: "停用默认共享并发组" });
  expect(within(dialog).getByRole("list", { name: "受影响的模型服务" }).textContent)
    .toMatch(/gpt-5-codex.*codex \/ openai.*Subscription.*3/);
  expect(command).toHaveBeenCalledExactlyOnceWith("node_account_scope", { nodeId: remote.nodeId, accountScope: "separate", preview: true }, "csrf");
  expect(refreshLive).not.toHaveBeenCalled();
  await user.click(within(dialog).getByRole("button", { name: splitExisting ? "拆分列出的服务" : "保留现有组" }));
  expect(command).toHaveBeenLastCalledWith("node_account_scope", { nodeId: remote.nodeId, accountScope: "separate", splitExisting }, "csrf");
  expect(refreshLive).toHaveBeenCalledOnce();
  expect(refreshSnapshot).toHaveBeenCalledOnce();

  await user.click(within(header).getByRole("button", { name: "解绑" }));
  const unbindDialog = screen.getByRole("dialog", { name: "解绑此节点？" });
  expect(unbindDialog.textContent).toContain("同时断开出站与入站关系，并立即中断");
  await user.click(within(unbindDialog).getByRole("button", { name: "解绑" }));
  expect(command).toHaveBeenLastCalledWith("node_revoke", { nodeId: remote.nodeId }, "csrf");
});

it("adds, renames, and updates a Bridge, folds technical details, and maps multi-bridge refusals", async () => {
  const user = userEvent.setup();
  const command = vi.fn(async () => ({ bridges: liveMesh.bridges })) as unknown as ReturnType<typeof vi.fn<ConsoleApi["command"]>>;
  const { inspector, refreshLive, refreshSnapshot } = open(liveMesh, command);
  await user.click(screen.getByRole("button", { name: /Home Bridge/ }));
  expect(within(inspector).queryByText("Relay ID")).toBeNull();
  await user.click(within(inspector).getByRole("button", { name: "技术详情" }));
  expect(within(inspector).getByText("Relay ID")).toBeTruthy();

  const aliasInput = within(inspector).getByRole("textbox", { name: "别名" });
  expect(aliasInput).toHaveProperty("value", "Home Bridge");
  expect(within(inspector).queryByRole("button", { name: "保存别名" })).toBeNull();
  await user.clear(aliasInput);
  await user.type(aliasInput, "Temp Draft");
  expect(within(inspector).getByRole("button", { name: "保存别名" })).toBeTruthy();
  await user.keyboard("{Escape}");
  expect(aliasInput).toHaveProperty("value", "Home Bridge");
  expect(within(inspector).queryByRole("button", { name: "保存别名" })).toBeNull();

  await user.clear(aliasInput);
  await user.type(aliasInput, "Singapore VPS");
  await user.click(within(inspector).getByRole("button", { name: "保存别名" }));
  expect(command).toHaveBeenLastCalledWith("mesh_configure", {
    action: "rename", bridgeId: liveMesh.bridges[0]!.bridgeId, label: "Singapore VPS",
  }, "csrf");
  await user.clear(aliasInput);
  await user.click(within(inspector).getByRole("button", { name: "保存别名" }));
  expect(command).toHaveBeenLastCalledWith("mesh_configure", {
    action: "rename", bridgeId: liveMesh.bridges[0]!.bridgeId, label: null,
  }, "csrf");
  expect(refreshSnapshot).not.toHaveBeenCalled();

  const bridgeHeader = inspector.querySelector("header") as HTMLElement;
  await user.click(within(bridgeHeader).getByRole("button", { name: "移除" }));
  await user.click(within(screen.getByRole("dialog", { name: "移除此桥接器？" })).getByRole("button", { name: "移除桥接器" }));
  expect(command).toHaveBeenLastCalledWith("mesh_configure", { action: "remove", bridgeId: liveMesh.bridges[0]!.bridgeId }, "csrf");
  expect(refreshLive).toHaveBeenCalledTimes(3);
  expect(refreshSnapshot).toHaveBeenCalledOnce();

  await user.click(screen.getByRole("button", { name: "添加桥接" }));
  const addLink = "hmb-bridge://c3ludGhldGlj";
  await user.type(within(inspector).getByRole("textbox", { name: "桥接链接" }), addLink);
  await user.click(within(inspector).getByRole("button", { name: "添加桥接器" }));
  expect(command).toHaveBeenLastCalledWith("mesh_configure", { action: "add", bridgeLink: addLink }, "csrf");

  await user.click(screen.getByRole("button", { name: /Home Bridge/ }));
  await user.type(within(inspector).getByRole("textbox", { name: "桥接链接" }), addLink);
  await user.click(within(inspector).getByRole("button", { name: "更新桥接器" }));
  expect(command).toHaveBeenLastCalledWith("mesh_configure", { action: "update", bridgeId: liveMesh.bridges[0]!.bridgeId, bridgeLink: addLink }, "csrf");

  command.mockRejectedValueOnce(new ApiError("BRIDGE_IN_USE", "Bridge has active peer bindings"));
  await user.click(within(bridgeHeader).getByRole("button", { name: "移除" }));
  const dialog = screen.getByRole("dialog", { name: "移除此桥接器？" });
  await user.click(within(dialog).getByRole("button", { name: "移除桥接器" }));
  await waitFor(() => expect(within(dialog).getByRole("alert").textContent)
    .toBe("此桥接器仍在使用中。请先解除绑定的设备或等待操作结束再移除。"));
});

it("lays out single-bridge triangle and many-spoke multi-bridge graphs deterministically without overlap", () => {
  const cards: Card[] = [localCard, ...Array.from({ length: 26 }, (_, index): Card => ({
    id: `peer-${index}`, kind: index % 2 ? "bridge" : "p2p", title: `Peer ${index}`, subtitle: "Linux", tag: "Peer",
    edgeLabel: index % 2 ? "38.2 ms · 桥接转发" : "12.5 ms · P2P", outbound: true,
    hubId: index % 2 ? "bridge:lab" : "bridge:home",
  }))];
  for (const hubs of [[bridgeNodeId("home")], [bridgeNodeId("home"), bridgeNodeId("lab")]]) {
    const positions = initialPositions(cards, hubs);
    expect(initialPositions([localCard, ...cards.slice(1).reverse()], hubs)).toEqual(positions);
    const boxes = [
      { id: LOCAL, ...positions[LOCAL], ...NODE_SIZES.local },
      ...hubs.map(id => ({ id, ...positions[id], ...NODE_SIZES.bridge })),
      ...cards.slice(1).map(card => ({ id: card.id, ...positions[card.id], ...cardSize(card.kind) })),
    ];
    for (let i = 0; i < boxes.length; i++) for (const other of boxes.slice(i + 1)) {
      const a = boxes[i]!;
      const b = other!;
      const separated = a.x + a.width <= b.x || b.x + b.width <= a.x
        || a.y + a.height <= b.y || b.y + b.height <= a.y;
      expect(separated, `${a.id} vs ${b.id}`).toBe(true);
    }
  }
  const select = vi.fn();
  render(<TooltipProvider><MeshCanvas cards={[localCard, cards[1]!, cards[2]!]}
    bridges={[liveMesh.bridges[0]!]} selected={bridgeNodeId(liveMesh.bridges[0]!.bridgeId)} onSelect={select} active /></TooltipProvider>);
  const bridge = document.querySelector<HTMLElement>(`[data-bridge-id="${liveMesh.bridges[0]!.bridgeId}"]`)!;
  expect(bridge.getAttribute("data-selected")).toBe("true");
  fireEvent.keyDown(bridge, { key: "Enter" });
  expect(select).toHaveBeenCalledWith(bridgeNodeId(liveMesh.bridges[0]!.bridgeId));
});

it("counts remote outbound work on the local card excluding local-node attempts", () => {
  const live: NodesLive = {
    ...liveMesh,
    activeExecutionsByNode: { [localNode.nodeId]: 4, [remote.nodeId]: 2 },
  };
  open(live);
  expect(document.querySelector('[data-mesh-target="local"]')?.textContent).toContain("入站 1 · 出站 2");
});

it("keeps Add Bridge reachable on a clean canvas, shows the component install hint, and removes jargon from the UI", async () => {
  const user = userEvent.setup();
  const live: NodesLive = { ...liveMesh, c4: { ...liveMesh.c4, available: false, pinnedVersion: "0.9.0-rc.9" } };
  open(live);
  const stage = document.querySelector('[data-slot="mesh-stage"]') as HTMLElement;
  expect(stage.querySelector(".mesh-hud")).toBeNull();
  expect(stage.querySelector(".mesh-legend")).toBeNull();
  expect(stage.querySelector(".mesh-footer")).toBeNull();
  const zoomBar = within(stage).getByRole("group", { name: "画布缩放" });
  expect(within(zoomBar).getAllByRole("button").map(btn => btn.getAttribute("aria-label"))).toEqual(["缩小", "放大", "适应画布", "重置布局"]);
  expect(zoomBar.textContent?.trim()).toBe("");
  expect(stage.textContent).toContain("添加桥接");
  expect(stage.textContent).not.toContain("c4 桥接器");
  expect(stage.textContent).not.toContain("中继");
  expect(stage.textContent).not.toContain("票据");
  expect(stage.textContent).not.toContain("个人信任网格");
  expect(stage.textContent).not.toContain("滚轮缩放");
  expect(stage.textContent).toContain("hey-my-buddy c4-install");
  expect(stage.textContent).toContain("0.9.0-rc.9");
  await user.click(within(stage).getByRole("button", { name: "添加桥接" }));
  const inspector = screen.getByLabelText("节点检查器");
  const headings = [...inspector.querySelectorAll("h3")].map(el => el.textContent);
  expect(headings).toEqual(["添加桥接", "加入 Mesh"]);
  await user.click(within(stage).getByRole("button", { name: "加入 Mesh" }));
  const joinHeadings = [...inspector.querySelectorAll("h3")].map(el => el.textContent);
  expect(joinHeadings).toEqual(["加入 Mesh", "添加桥接"]);
});

it("selects among multiple Bridges in a scalable dropdown list with search above six entries", async () => {
  const user = userEvent.setup();
  const bridges = Array.from({ length: 7 }, (_, index) => ({
    ...liveMesh.bridges[0]!,
    bridgeId: `bridge-${index + 1}`,
    label: index === 0 ? "Home Bridge" : index === 6 ? "Tokyo Bridge" : `Bridge ${index + 1}`,
    bridgeUrl: `https://b${index + 1}.example.invalid:8443`,
    peers: index === 0 ? liveMesh.bridges[0]!.peers : [],
  }));
  const command = vi.fn<ConsoleApi["command"]>().mockResolvedValue({
    inviteId: "inv-tokyo", bridgeId: "bridge-7", direction: "one-way",
    expiresAt: Math.floor(Date.now() / 1000) + 600, link: encodePairing({ ...pairingPayload, direction: "one-way" }),
  });
  const view = open({ ...liveMesh, bridges }, command);
  const picker = view.inspector.querySelector<HTMLButtonElement>('[data-slot="pairing-bridge-picker"]')!;
  expect(picker.textContent).toContain("Home Bridge");
  await user.click(picker);
  const search = screen.getByRole("searchbox", { name: "搜索桥接器" });
  await user.type(search, "Tokyo");
  const options = screen.getAllByRole("option");
  expect(options).toHaveLength(1);
  await user.click(options[0]!);
  expect(picker.getAttribute("data-selected-bridge-id")).toBe("bridge-7");
  expect(picker.textContent).toContain("Tokyo Bridge");
  await user.click(within(view.inspector).getByRole("button", { name: "生成组网链接" }));
  expect(command).toHaveBeenCalledWith("mesh_invite", { bridgeId: "bridge-7", direction: "one-way" }, "csrf");
});
