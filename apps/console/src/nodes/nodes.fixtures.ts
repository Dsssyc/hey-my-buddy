import { fixtureBridge, localNode, remoteNode } from "../node-fixtures";
import type { NodesLive } from "./types";

export const emptyLive: NodesLive = {
  boardId: "00000000-0000-4000-8000-000000000048",
  bridges: [],
  c4: { available: true, version: "0.9.0-rc.9", pinnedVersion: "0.9.0-rc.9",
    minimumVersion: "0.9.0-rc.9", source: "private" },
  inboundPeers: [], inboundExecutions: [], activeExecutionsByNode: {}, activeInvites: [], authRevokedNodeIds: [],
  workspaceRoot: null,
};

export const liveMesh: NodesLive = {
  ...emptyLive,
  bridges: [fixtureBridge],
  inboundPeers: [{ boardId: remoteNode.peerBoardId!, peerNodeId: remoteNode.nodeId, peerNodeName: remoteNode.nodeName,
    pairedAt: "2026-12-19T00:00:00Z", activeCount: 1, state: "active", bridgeId: fixtureBridge.bridgeId }],
  inboundExecutions: [{
    boardId: remoteNode.peerBoardId!, nodeId: localNode.nodeId, taskId: "task", attemptId: "attempt", generation: 3,
    ledgerId: "ledger", status: "running", stopped: false, cancelRequested: false, stopInitiator: null, terminationReason: null,
    sourceNodeName: remoteNode.nodeName, acceptedAt: null, startedAt: "2026-12-19T00:00:00Z", finishedAt: null,
    displayHarness: "codex", displayModel: "gpt-5-codex",
  }],
  activeExecutionsByNode: { [remoteNode.nodeId]: 1 },
};
