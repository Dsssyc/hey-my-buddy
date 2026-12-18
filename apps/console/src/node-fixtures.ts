import type { ConcurrencyGroup, CoolingGroup, ExecutionNode, NodeNetwork, Snapshot, StandaloneCooling } from "./types";

export const localNode: ExecutionNode = {
  nodeId: "node-local", nodeName: "mac-0000", userAlias: "local", alias: "local", isLocal: true, platform: "Darwin", arch: "arm64",
  accountScope: "shared", peerBoardId: null,
  trustState: "active", relayRoute: null, createdAt: "2026-11-01T00:00:00Z", updatedAt: "2026-11-01T00:00:00Z",
};
export const remoteNode: ExecutionNode = {
  ...localNode, nodeId: "node-remote", nodeName: "Windows lab", userAlias: null, alias: "Windows lab", isLocal: false,
  accountScope: "separate", peerBoardId: "00000000-0000-4000-8000-000000000002",
  platform: "Windows", arch: "AMD64", relayRoute: "hmb-node-node-remote",
};
export const offlineNetwork: NodeNetwork = {
  configured: false, state: "offline", boardId: "fixture-board", relayId: null, bridgeUrl: null,
};
export const nodeSnapshotFields: Pick<
  Snapshot,
  "executionNodes" | "nodeNetwork" | "harnessesByNode" | "concurrencyGroups" | "coolingGroups" | "standaloneCooling"
> = {
  executionNodes: [], nodeNetwork: offlineNetwork, harnessesByNode: {}, concurrencyGroups: [], coolingGroups: [], standaloneCooling: [],
};

export function concurrencyGroup(groupId: string, fields: Partial<ConcurrencyGroup> = {}): ConcurrencyGroup {
  return { groupId, name: groupId, active: 0, limit: null, effectiveLimit: 2, members: [], ...fields };
}

export function coolingGroup(groupId: string, fields: Partial<CoolingGroup> = {}): CoolingGroup {
  return { groupId, name: groupId, coolingUntil: null, consecutiveRejections: 0, members: [], ...fields };
}

export function standaloneCooling(fields: Partial<StandaloneCooling> = {}): StandaloneCooling {
  return {
    nodeId: localNode.nodeId, nodeAlias: localNode.alias, harness: "dsh", provider: "deepseek-official",
    model: "deepseek-flash", enabledEffortCount: 1, coolingUntil: null, consecutiveRejections: 1, ...fields,
  };
}
