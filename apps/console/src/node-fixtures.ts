import type { BridgeView, ConcurrencyGroup, CoolingGroup, ExecutionNode, Snapshot, StandaloneCooling } from "./types";

export const localNode: ExecutionNode = {
  nodeId: "node-local", nodeName: "mac-0000", userAlias: "local", alias: "local", isLocal: true, platform: "Darwin", arch: "arm64",
  accountScope: "shared", peerBoardId: null, bridgeId: null,
  trustState: "active", relayRoute: null, createdAt: "2026-11-01T00:00:00Z", updatedAt: "2026-11-01T00:00:00Z",
};
export const remoteNode: ExecutionNode = {
  ...localNode, nodeId: "node-remote", nodeName: "Windows lab", userAlias: null, alias: "Windows lab", isLocal: false,
  accountScope: "separate", peerBoardId: "00000000-0000-4000-8000-000000000002", bridgeId: "bridge-fixture",
  platform: "Windows", arch: "AMD64", relayRoute: "hmb-node-node-remote",
};
export const fixtureBridge: BridgeView = {
  bridgeId: "bridge-fixture", label: "Home Bridge", configured: true, state: "online",
  bridgeUrl: "https://bridge.synthetic.invalid", relayId: "hmb-node-node-local",
  seedUrl: "iroh://test", peers: [{
    nodeId: remoteNode.nodeId, relayId: remoteNode.relayRoute, status: "Alive", routeCount: 3,
    selectedPath: { kind: "direct_ipv6", rttMs: 12.5, sentBytes: 120, receivedBytes: 300 },
  }], lastError: null,
};
export const nodeSnapshotFields: Pick<
  Snapshot,
  "executionNodes" | "bridges" | "harnessesByNode" | "concurrencyGroups" | "coolingGroups" | "standaloneCooling"
> = {
  executionNodes: [], bridges: [], harnessesByNode: {}, concurrencyGroups: [], coolingGroups: [], standaloneCooling: [],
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
