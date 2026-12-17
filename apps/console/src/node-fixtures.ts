import type { ExecutionNode, NodeNetwork, QuotaGroup, Snapshot } from "./types";

export const localNode: ExecutionNode = {
  nodeId: "node-local", nodeName: "local", userAlias: null, alias: "local", isLocal: true, platform: "Darwin", arch: "arm64",
  trustState: "active", relayRoute: null, createdAt: "2026-11-01T00:00:00Z", updatedAt: "2026-11-01T00:00:00Z",
};
export const remoteNode: ExecutionNode = {
  ...localNode, nodeId: "node-remote", nodeName: "Windows lab", alias: "Windows lab", isLocal: false,
  platform: "Windows", arch: "AMD64", relayRoute: "hmb-node-node-remote",
};
export const offlineNetwork: NodeNetwork = {
  configured: false, state: "offline", boardId: "fixture-board", relayId: null, bridgeUrl: null,
};
export const nodeSnapshotFields: Pick<Snapshot, "executionNodes" | "nodeNetwork" | "harnessesByNode" | "quotaGroups"> = {
  executionNodes: [], nodeNetwork: offlineNetwork, harnessesByNode: {}, quotaGroups: [],
};

export function quotaGroup(groupId: string, fields: Partial<QuotaGroup> = {}): QuotaGroup {
  return { groupId, name: groupId, active: 0, limit: null, effectiveLimit: 2, consecutiveRejections: 0,
    coolingUntil: null, members: [], ...fields };
}
