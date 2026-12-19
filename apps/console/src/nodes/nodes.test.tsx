import { act, cleanup, fireEvent, render, renderHook, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, expect, it, vi } from "vitest";
import { ApiError, createApi, type ConsoleApi } from "../api";
import { localNode, remoteNode } from "../node-fixtures";
import { TooltipProvider } from "../components/ui/tooltip";
import { snapshot } from "../buddies/roles.testing";
import { MeshCanvas } from "./MeshCanvas";
import { NodesView } from "./NodesView";
import { BRIDGE, LOCAL, NODE_SIZES, bridgeNodeId, cardSize, initialPositions, type Card } from "./layout";
import { emptyLive, liveMesh } from "./nodes.fixtures";
import { useNodesLive } from "./use-nodes-live";
import type { NodesLive } from "./types";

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

it("accepts real 0.85.0 topology shapes and rejects retired pairing fields or added secret fields", async () => {
  const fixture = structuredClone(liveMesh);
  const fetcher = vi.fn(async () => Response.json(fixture)) as typeof fetch;
  const api = createApi("/fixture", fetcher);
  const controller = new AbortController();
  expect(await api.nodesLive(controller.signal)).toEqual(liveMesh);
  expect(fetcher).toHaveBeenCalledWith("/fixture/api/nodes/live", expect.objectContaining({ cache: "no-store", signal: controller.signal }));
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

it("exposes single-node onboarding and keyboard selection for ghost targets", async () => {
  const { inspector, command, refreshLive } = open(emptyLive);
  await userEvent.setup().click(within(inspector).getByRole("button", { name: "配置桥接器" }));
  expect(within(inspector).getByRole("heading", { name: "连接个人网格" })).toBeTruthy();
  const user = userEvent.setup();
  await user.type(within(inspector).getByRole("textbox", { name: "桥接器地址" }), "https://synthetic.invalid");
  await user.type(within(inspector).getByLabelText("桥接器令牌"), "synthetic");
  await user.click(within(inspector).getByRole("button", { name: "应用桥接器设置" }));
  expect(command).toHaveBeenCalledWith("mesh_configure", { action: "add", network: { bridge: "https://synthetic.invalid", bridgeToken: "synthetic" } }, "csrf");
  await waitFor(() => expect(refreshLive).toHaveBeenCalledOnce());
  const ghost = document.querySelector<HTMLElement>('[data-mesh-target="join"]')!;
  fireEvent.keyDown(ghost, { key: " " });
  expect(within(inspector).getByRole("textbox", { name: "配对票据" })).toBe(document.activeElement);
});

it("accepts only hmb-pair tickets, rejects retired hmb-mesh links, and explains PAIRING_CONFLICT", async () => {
  const command = vi.fn(async () => ({ requestId: "ticket", status: "complete",
    peer: { nodeId: remote.nodeId, nodeName: remote.nodeName, boardId: remote.peerBoardId,
      platform: remote.platform, arch: remote.arch, contractVersion: "0.85.0", relayRoute: remote.relayRoute } }));
  const { inspector, refreshLive } = open(emptyLive, command as unknown as ReturnType<typeof vi.fn<ConsoleApi["command"]>>);
  const user = userEvent.setup();
  fireEvent.keyDown(document.querySelector('[data-mesh-target="join"]')!, { key: "Enter" });
  const input = within(inspector).getByRole("textbox", { name: "配对票据" });
  await user.type(input, "hmb-mesh://c3ludGhldGlj");
  await user.click(within(inspector).getByRole("button", { name: "加入并配对" }));
  expect(command).not.toHaveBeenCalled();
  expect(within(inspector).getByRole("alert").textContent).toContain("hmb-pair://");

  await user.clear(input);
  const link = "hmb-pair://c3ludGhldGlj";
  await user.type(input, link);
  await user.click(within(inspector).getByRole("radio", { name: "单向授权" }));
  await user.click(within(inspector).getByRole("button", { name: "加入并配对" }));
  expect(command).toHaveBeenCalledExactlyOnceWith("mesh_pair", { target: link, bidirectional: false }, "csrf");
  expect(refreshLive).toHaveBeenCalledOnce();

  command.mockRejectedValueOnce(new ApiError("PAIRING_CONFLICT", "This pairing conflicts with an existing node or Bridge binding."));
  await user.type(input, link);
  await user.click(within(inspector).getByRole("button", { name: "加入并配对" }));
  expect(within(inspector).getByRole("alert").textContent).toBe("此配对与现有节点或桥接器绑定冲突。");
});

it("invites devices with one-step mesh_invite and requires confirmation before stopping inbound work", async () => {
  const user = userEvent.setup();
  const command = vi.fn(async (operation: string) => operation === "mesh_invite"
    ? { link: "hmb-pair://synthetic", inviteId: "inv-1", expiresAt: 1_900_000_000 }
    : { accepted: true }) as unknown as ReturnType<typeof vi.fn<ConsoleApi["command"]>>;
  const { inspector } = open(liveMesh, command);
  await user.click(screen.getByRole("button", { name: "邀请设备加入" }));
  expect(command).toHaveBeenCalledWith("mesh_invite", {}, "csrf");
  expect(within(inspector).getByRole("textbox", { name: "配对票据" })).toHaveProperty("value", "hmb-pair://synthetic");

  await user.click(within(inspector).getByRole("button", { name: "停止执行" }));
  const dialog = screen.getByRole("dialog", { name: "停止本次入站执行？" });
  expect(command).toHaveBeenCalledTimes(1);
  await user.click(within(dialog).getByRole("button", { name: "停止执行" }));
  expect(command).toHaveBeenLastCalledWith("inbound_stop", { boardId: remote.peerBoardId, nodeId: localNode.nodeId,
    taskId: "task", attemptId: "attempt", generation: 3, ledgerId: "ledger" }, "csrf");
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

it("adds and updates a Bridge from a bridge link and maps the multi-bridge refusals", async () => {
  const user = userEvent.setup();
  const command = vi.fn(async () => ({ bridges: liveMesh.bridges })) as unknown as ReturnType<typeof vi.fn<ConsoleApi["command"]>>;
  const { inspector, refreshLive, refreshSnapshot } = open(liveMesh, command);
  await user.click(screen.getByRole("button", { name: /Home Bridge/ }));
  await user.click(within(inspector).getByRole("button", { name: "移除桥接器" }));
  await user.click(within(screen.getByRole("dialog", { name: "移除此桥接器？" })).getByRole("button", { name: "移除桥接器" }));
  expect(command).toHaveBeenCalledWith("mesh_configure", { action: "remove", bridgeId: liveMesh.bridges[0]!.bridgeId }, "csrf");
  expect(refreshLive).toHaveBeenCalledOnce();
  expect(refreshSnapshot).toHaveBeenCalledOnce();

  await user.click(screen.getByRole("button", { name: "配置桥接器" }));
  const addLink = "hmb-bridge://c3ludGhldGlj";
  await user.type(within(inspector).getByRole("textbox", { name: "桥接配置链接" }), addLink);
  await user.click(within(inspector).getByRole("button", { name: "从链接添加" }));
  expect(command).toHaveBeenLastCalledWith("mesh_configure", { action: "add", bridgeLink: addLink }, "csrf");

  await user.click(screen.getByRole("button", { name: /Home Bridge/ }));
  await user.type(within(inspector).getByRole("textbox", { name: "桥接配置链接" }), addLink);
  await user.click(within(inspector).getByRole("button", { name: "应用桥接配置链接" }));
  expect(command).toHaveBeenLastCalledWith("mesh_configure", { action: "update", bridgeId: liveMesh.bridges[0]!.bridgeId, bridgeLink: addLink }, "csrf");

  command.mockRejectedValueOnce(new ApiError("BRIDGE_IN_USE", "Bridge has active peer bindings"));
  await user.click(within(inspector).getByRole("button", { name: "移除桥接器" }));
  const dialog = screen.getByRole("dialog", { name: "移除此桥接器？" });
  await user.click(within(dialog).getByRole("button", { name: "移除桥接器" }));
  await waitFor(() => expect(within(dialog).getByRole("alert").textContent)
    .toBe("此桥接器仍在使用中。请先断开绑定的同伴或等待操作结束再移除。"));
});

it("lays out many spokes and multiple Bridges deterministically without overlap and reflects Bridge selection", () => {
  const cards: Card[] = [localCard, ...Array.from({ length: 26 }, (_, index): Card => ({
    id: `peer-${index}`, kind: index % 2 ? "bridge" : "p2p", title: `Peer ${index}`, subtitle: "Linux", tag: "Peer",
    edgeLabel: index % 2 ? "38.2 ms · 桥接转发" : "12.5 ms · P2P", outbound: true,
    owner: index % 2 ? "bridge:lab" : LOCAL,
  }))];
  const hubs = [bridgeNodeId("home"), bridgeNodeId("lab")];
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

it("keeps Configure Bridge reachable when already networked, shows the c4 install hint and uses bridge terminology", async () => {
  const user = userEvent.setup();
  const live: NodesLive = { ...liveMesh, c4: { ...liveMesh.c4, available: false, pinnedVersion: "0.9.0-rc.7" } };
  open(live);
  const stage = document.querySelector('[data-slot="mesh-stage"]') as HTMLElement;
  expect(stage.textContent).toContain("桥接转发");
  expect(stage.textContent).toContain("桥接器");
  expect(stage.textContent).not.toContain("中继");
  expect(stage.textContent).toContain("hey-my-buddy c4-install");
  expect(stage.textContent).toContain("0.9.0-rc.7");
  await user.click(within(stage).getByRole("button", { name: "配置桥接器" }));
  const inspector = screen.getByLabelText("节点检查器");
  const headings = [...inspector.querySelectorAll("h3")].map(el => el.textContent);
  expect(headings).toEqual(["添加桥接器", "输入票据加入"]);
  await user.click(within(stage).getByRole("button", { name: "输入票据加入" }));
  const joinHeadings = [...inspector.querySelectorAll("h3")].map(el => el.textContent);
  expect(joinHeadings).toEqual(["输入票据加入", "添加桥接器"]);
});
