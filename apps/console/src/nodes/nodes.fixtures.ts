import { localNode, offlineNetwork, remoteNode } from "../node-fixtures";
import type { NodesLive } from "./types";

export const emptyLive: NodesLive = {
  network: { ...offlineNetwork, seedUrl: null, peers: [] },
  discoveredPeers: [], pairingRequests: [], inboundPeers: [], inboundExecutions: [], activeExecutionsByNode: {},
};

export const incoming = {
  side: "incoming", requestId: "incoming-request", nodeId: "new-peer", nodeName: "Studio laptop", boardId: "incoming-board",
  status: "pending", direction: "bidirectional", sas: "042917", expiresAt: 1_900_000_000,
} as const;

export const liveMesh: NodesLive = {
  ...emptyLive,
  network: { ...emptyLive.network, configured: true, state: "online", bridgeUrl: "https://bridge.synthetic.invalid",
    seedUrl: "iroh://test", relayId: "hmb-node-node-local", peers: [{
      nodeId: remoteNode.nodeId, relayId: remoteNode.relayRoute, status: "Alive", routeCount: 3,
      selectedPath: { kind: "direct_ipv6", rttMs: 12.5, sentBytes: 120, receivedBytes: 300 },
    }] },
  pairingRequests: [incoming],
  inboundPeers: [{ boardId: remoteNode.peerBoardId!, peerNodeId: remoteNode.nodeId, peerNodeName: remoteNode.nodeName,
    pairedAt: "2026-12-19T00:00:00Z", activeCount: 1, state: "active" }],
  inboundExecutions: [{
    boardId: remoteNode.peerBoardId!, nodeId: localNode.nodeId, taskId: "task", attemptId: "attempt", generation: 3,
    ledgerId: "ledger", status: "running", stopped: false, cancelRequested: false, stopInitiator: null, terminationReason: null,
    sourceNodeName: remoteNode.nodeName, acceptedAt: null, startedAt: "2026-12-19T00:00:00Z", finishedAt: null,
    displayHarness: "codex", displayModel: "gpt-5-codex",
  }],
  activeExecutionsByNode: { [remoteNode.nodeId]: 1 },
};
