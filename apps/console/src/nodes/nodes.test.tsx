import { act, cleanup, fireEvent, render, renderHook, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { ApiError, createApi, type ConsoleApi } from "../api";
import { localNode, remoteNode } from "../node-fixtures";
import { TooltipProvider } from "../components/ui/tooltip";
import { snapshot } from "../buddies/roles.testing";
import { MeshCanvas } from "./MeshCanvas";
import { NodesView } from "./NodesView";
import { meshLayout, BRIDGE, LOCAL, type Card } from "./layout";
import { emptyLive, liveMesh } from "./nodes.fixtures";
import { useNodesLive } from "./use-nodes-live";
import { usePairingCompletion } from "./use-node-actions";
import type { NodesLive, PairingRequest } from "./types";

const remote = { ...remoteNode, accountScope: "shared" } as const;
const localCard = { id: LOCAL, kind: "local", title: "Workshop", subtitle: "macOS / ARM64", tag: "本机" } as const;

afterEach(() => {
  cleanup();
  vi.restoreAllMocks();
  vi.useRealTimers();
});

function open(live: NodesLive, command = vi.fn<ConsoleApi["command"]>()) {
  const refreshLive = vi.fn(async () => {});
  const refreshSnapshot = vi.fn(async () => {});
  render(<TooltipProvider>
    <NodesView api={{ command } as unknown as ConsoleApi} snapshot={snapshot({ extra: { executionNodes: [localNode, remote] } })}
      active writable live={live} readError={null} refreshLive={refreshLive} refreshSnapshot={refreshSnapshot} onExpired={vi.fn()} />
  </TooltipProvider>);
  return { command, refreshLive, refreshSnapshot, inspector: screen.getByRole("complementary", { name: "节点检查器" }) };
}

it("accepts real topology shapes and rejects incomplete bindings, malformed codes, and added secret fields", async () => {
  const fixture = structuredClone(liveMesh);
  const fetcher = vi.fn(async () => Response.json(fixture)) as typeof fetch;
  const api = createApi("/fixture", fetcher);
  const controller = new AbortController();
  expect(await api.nodesLive(controller.signal)).toEqual(liveMesh);
  expect(fetcher).toHaveBeenCalledWith("/fixture/api/nodes/live", expect.objectContaining({ cache: "no-store", signal: controller.signal }));
  const request = fixture.pairingRequests[0];
  request.sas = "42917";
  await expect(api.nodesLive()).rejects.toMatchObject({ code: "INVALID_RESPONSE" });
  request.sas = "042917";
  Object.assign(fixture.network.peers[0], { token: "secret" });
  await expect(api.nodesLive()).rejects.toMatchObject({ code: "INVALID_RESPONSE" });
  Reflect.deleteProperty(fixture.network.peers[0], "token");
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

it("exposes the onboarding actions and accepts keyboard selection for both ghost targets", async () => {
  const { inspector, command, refreshLive } = open(emptyLive);
  await userEvent.setup().click(within(inspector).getByRole("button", { name: "配置 Bridge" }));
  expect(within(inspector).getByRole("heading", { name: "连接个人网格" })).toBeTruthy();
  const user = userEvent.setup();
  await user.type(within(inspector).getByRole("textbox", { name: "Bridge 地址" }), "https://synthetic.invalid");
  await user.type(within(inspector).getByLabelText("Bridge Token"), "synthetic");
  await user.click(within(inspector).getByRole("button", { name: "应用配置" }));
  expect(command).toHaveBeenCalledWith("mesh_configure", { network: { bridge: "https://synthetic.invalid", bridgeToken: "synthetic" } }, "csrf");
  await waitFor(() => expect(refreshLive).toHaveBeenCalledOnce());
  const ghost = document.querySelector<SVGGElement>('[data-mesh-target="join"]')!;
  fireEvent.keyDown(ghost, { key: " " });
  expect(within(inspector).getByRole("textbox", { name: "网格链接或配对票据" })).toBe(document.activeElement);
});

it.each(["mesh", "pair"])("submits a single-line hmb-%s link to its matching operation", async kind => {
  const command = vi.fn(async () => ({ requestId: "ticket", status: "complete",
    peer: { nodeId: remote.nodeId, nodeName: remote.nodeName, boardId: remote.peerBoardId,
      platform: remote.platform, arch: remote.arch, contractVersion: "0.84.0", relayRoute: remote.relayRoute } }));
  const { inspector, refreshLive } = open(emptyLive, command as unknown as ReturnType<typeof vi.fn<ConsoleApi["command"]>>);
  const user = userEvent.setup();
  fireEvent.keyDown(document.querySelector('[data-mesh-target="join"]')!, { key: "Enter" });
  const link = `hmb-${kind}://c3ludGhldGlj`;
  await user.type(within(inspector).getByRole("textbox", { name: "网格链接或配对票据" }), link);
  if (kind === "pair") await user.click(within(inspector).getByRole("radio", { name: "单向授权" }));
  await user.click(within(inspector).getByRole("button", { name: kind === "pair" ? "兑换配对票据" : "加入网格" }));
  expect(command).toHaveBeenCalledExactlyOnceWith(kind === "pair" ? "mesh_pair" : "mesh_join",
    kind === "pair" ? { target: link, bidirectional: false } : { link }, "csrf");
  expect(refreshLive).toHaveBeenCalledOnce();
});

it("requires a bound inbound execution confirmation and refreshes after approving SAS", async () => {
  const user = userEvent.setup();
  const { inspector, command, refreshLive } = open(liveMesh);
  await user.click(within(inspector).getByRole("button", { name: "停止执行" }));
  const dialog = screen.getByRole("dialog", { name: "停止本次入站执行？" });
  expect(command).not.toHaveBeenCalled();
  await user.click(within(dialog).getByRole("button", { name: "停止执行" }));
  expect(command).toHaveBeenCalledWith("inbound_stop", { boardId: remote.peerBoardId, nodeId: localNode.nodeId,
    taskId: "task", attemptId: "attempt", generation: 3, ledgerId: "ledger" }, "csrf");
  await user.click(screen.getByRole("button", { name: /Studio laptop/ }));
  expect(within(inspector).getByText("042 917")).toBeTruthy();
  expect(within(inspector).getByText("双向互信")).toBeTruthy();
  await user.click(within(inspector).getByRole("button", { name: "确认验证码并批准" }));
  expect(command).toHaveBeenLastCalledWith("mesh_approve", { requestId: "incoming-request" }, "csrf");
  expect(refreshLive).toHaveBeenCalledTimes(2);
});

it.each([true, false])("previews affected model services before applying separate scope (split=%s)", async splitExisting => {
  const command = vi.fn(async () => ({ nodeId: remote.nodeId, accountScope: "separate", currentAccountScope: "shared",
    preview: true, splitExisting: false, affectedMembers: [{ harness: "codex", provider: "openai", model: "gpt-5-codex",
      currentGroupId: "codex", currentGroupName: "Subscription", currentLimit: 3, enabledEffortCount: 1 }],
  })) as unknown as ReturnType<typeof vi.fn<ConsoleApi["command"]>>;
  const { inspector, refreshLive, refreshSnapshot } = open(liveMesh, command);
  const user = userEvent.setup();
  await user.click(screen.getByRole("button", { name: /Windows lab/ }));
  await user.click(within(inspector).getByRole("radio", { name: "独立账号" }));
  const dialog = await screen.findByRole("dialog", { name: "切换到独立账号" });
  expect(within(dialog).getByRole("list", { name: "受影响的模型服务" }).textContent)
    .toMatch(/gpt-5-codex.*codex \/ openai.*Subscription.*3/);
  expect(command).toHaveBeenCalledExactlyOnceWith("node_account_scope", { nodeId: remote.nodeId, accountScope: "separate", preview: true }, "csrf");
  expect(refreshLive).not.toHaveBeenCalled();
  await user.click(within(dialog).getByRole("button", { name: splitExisting ? "拆分列出的服务" : "保留现有组" }));
  expect(command).toHaveBeenLastCalledWith("node_account_scope", { nodeId: remote.nodeId, accountScope: "separate", splitExisting }, "csrf");
  expect(refreshLive).toHaveBeenCalledOnce();
  expect(refreshSnapshot).toHaveBeenCalledOnce();
});

it("completes an outgoing request only while the Nodes view is active", async () => {
  vi.useFakeTimers();
  const request: PairingRequest = { side: "outgoing", requestId: "outgoing", nodeId: remote.nodeId, nodeName: remote.nodeName,
    status: "pending", sas: "008571", expiresAt: Math.floor(Date.now() / 1000) + 180 };
  const peer = { nodeId: remote.nodeId, nodeName: remote.nodeName, boardId: remote.peerBoardId, relayRoute: remote.relayRoute,
    contractVersion: "0.84.0", platform: remote.platform, arch: remote.arch };
  const command = vi.fn()
    .mockResolvedValueOnce({ requestId: "outgoing", peer, status: "pending" })
    .mockResolvedValueOnce({ requestId: "outgoing", peer, status: "complete" });
  const commands = { api: { command }, csrf: "csrf", writable: true, refreshLive: vi.fn(async () => {}),
    refreshSnapshot: vi.fn(async () => {}), onExpired: vi.fn() };
  const { result, rerender } = renderHook(({ active }) => usePairingCompletion(commands, active, [request]), { initialProps: { active: false } });
  await act(async () => { await vi.advanceTimersByTimeAsync(4000); });
  expect(command).not.toHaveBeenCalled();
  rerender({ active: true });
  await act(async () => { await vi.advanceTimersByTimeAsync(4000); });
  expect(command).toHaveBeenCalledTimes(2);
  expect(command).toHaveBeenLastCalledWith("mesh_complete", { requestId: "outgoing" }, "csrf");
  expect(commands.refreshLive).toHaveBeenCalledTimes(2);
  expect(commands.refreshSnapshot).toHaveBeenCalledOnce();
  expect(result.current).toEqual({ name: remote.nodeName });
  await act(async () => { await vi.advanceTimersByTimeAsync(4000); });
  expect(command).toHaveBeenCalledTimes(2);
});

it("reports the current service’s mesh-disable refusal without changing the topology", async () => {
  const command = vi.fn(async () => { throw new ApiError("FORBIDDEN", "Changing Board networking requires local service authority"); });
  const { inspector } = open(liveMesh, command);
  await userEvent.setup().click(screen.getByRole("button", { name: "c4 Bridge" }));
  await userEvent.setup().click(within(inspector).getByRole("button", { name: "停用网格" }));
  await userEvent.setup().click(within(screen.getByRole("dialog")).getByRole("button", { name: "停用网格" }));
  expect(command).toHaveBeenCalledWith("node_network", { action: "disable" }, "csrf");
  expect(within(inspector).getByRole("alert").textContent).toBe("当前服务要求从本机命令行停用网格。");
  expect(screen.getByRole("button", { name: /Windows lab/ })).toBeTruthy();
});

it("draws deterministic, separated pills with many spokes and suppresses SVG motion when reduced", () => {
  const cards: Card[] = [localCard, ...Array.from({ length: 26 }, (_, index): Card => ({
    id: `peer-${index}`, kind: index % 2 ? "bridge" : "p2p", title: `Peer ${index}`, subtitle: "Linux", tag: "Peer",
    edgeLabel: index % 2 ? "38.2 ms · Bridge" : "12.5 ms · P2P", outbound: true,
  }))];
  const layout = meshLayout(cards, true);
  expect(meshLayout([localCard, ...cards.slice(1).reverse()], true)).toEqual(layout);
  for (const edge of layout.edges) expect(edge.curve.start).toEqual(layout.positions[edge.kind === "bridge" ? BRIDGE : LOCAL]);
  const pills = layout.edges.map(edge => edge.pill!);
  for (let i = 0; i < pills.length; i++) for (const other of pills.slice(i + 1)) {
    const pill = pills[i];
    expect(Math.abs(pill.x - other.x) >= (pill.width + other.width) / 2
      || Math.abs(pill.y - other.y) >= (pill.height + other.height) / 2).toBe(true);
  }
  vi.stubGlobal("matchMedia", () => ({ matches: true, addEventListener: vi.fn(), removeEventListener: vi.fn() }));
  const select = vi.fn();
  const { container } = render(<TooltipProvider><MeshCanvas cards={cards} configured bridgeHost="synthetic.invalid"
    bridgeOnline selected={LOCAL} onSelect={select} active /></TooltipProvider>);
  expect(container.querySelectorAll("animateMotion")).toHaveLength(0);
  fireEvent.keyDown(screen.getByRole("button", { name: "c4 Bridge" }), { key: "Enter" });
  expect(select).toHaveBeenCalledWith(BRIDGE);
  vi.unstubAllGlobals();
});

it("counts remote outbound work on the local card and completes outgoing pairing while on another tab", async () => {
  vi.useFakeTimers();
  vi.spyOn(document, "visibilityState", "get").mockReturnValue("visible");
  const request: PairingRequest = { side: "outgoing", requestId: "outgoing", nodeId: remote.nodeId, nodeName: remote.nodeName,
    status: "pending", sas: "008571", expiresAt: Math.floor(Date.now() / 1000) + 180 };
  const peer = { nodeId: remote.nodeId, nodeName: remote.nodeName, boardId: remote.peerBoardId, relayRoute: remote.relayRoute,
    contractVersion: "0.84.0", platform: remote.platform, arch: remote.arch };
  const command = vi.fn(async () => ({ requestId: "outgoing", peer, status: "complete" })) as unknown as ReturnType<typeof vi.fn<ConsoleApi["command"]>>;
  const refreshLive = vi.fn(async () => {});
  const refreshSnapshot = vi.fn(async () => {});
  const live: NodesLive = {
    ...liveMesh,
    pairingRequests: [request],
    activeExecutionsByNode: { [localNode.nodeId]: 4, [remote.nodeId]: 2 },
  };
  render(<TooltipProvider>
    <NodesView api={{ command } as unknown as ConsoleApi} snapshot={snapshot({ extra: { executionNodes: [localNode, remote] } })}
      active={false} writable live={live} readError={null} refreshLive={refreshLive} refreshSnapshot={refreshSnapshot} onExpired={vi.fn()} />
  </TooltipProvider>);
  expect(document.querySelector('[data-mesh-target="local"]')?.textContent).toContain("入站 1 · 出站 2");
  await act(async () => { await vi.advanceTimersByTimeAsync(2000); });
  expect(command).toHaveBeenCalledWith("mesh_complete", { requestId: "outgoing" }, "csrf");
  expect(refreshLive).toHaveBeenCalledOnce();
  expect(refreshSnapshot).toHaveBeenCalledOnce();
});
