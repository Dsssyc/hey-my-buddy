import type { BridgeView, ExecutionNode, LivePeer } from "../types";
import type { NodesLive, PairingDirection } from "./types";

export type LinkKind = "p2p" | "bridge" | "offline" | "online";

export function collaborationDirection(node: ExecutionNode, live: NodesLive): PairingDirection {
  return live.inboundPeers.some(peer => peer.state === "active"
    && (peer.boardId === node.peerBoardId || peer.peerNodeId === node.nodeId)) ? "bidirectional" : "one-way";
}

export function isAuthRevoked(node: ExecutionNode, live: NodesLive): boolean {
  return live.authRevokedNodeIds.includes(node.nodeId);
}

function peerMatches(node: ExecutionNode, peer: LivePeer): boolean {
  return peer.nodeId === node.nodeId || (node.relayRoute !== null && peer.relayId === node.relayRoute);
}

/** The configured Bridge that owns a paired node, when one is recorded. */
export function bridgeFor(node: ExecutionNode, bridges: readonly BridgeView[]): BridgeView | undefined {
  if (node.isLocal || node.trustState !== "active") return undefined;
  if (node.bridgeId !== null) return bridges.find(bridge => bridge.bridgeId === node.bridgeId);
  const byPeer = bridges.find(bridge => bridge.peers.some(peer => peerMatches(node, peer)));
  return byPeer ?? (bridges.length === 1 ? bridges[0] : undefined);
}

/** The node's live peer row, looked up inside its owning Bridge's peers list. */
export function peerFor(node: ExecutionNode, bridges: readonly BridgeView[]): LivePeer | undefined {
  if (node.isLocal || node.trustState !== "active") return undefined;
  const owner = bridgeFor(node, bridges);
  if (owner) return owner.peers.find(peer => peerMatches(node, peer));
  if (node.bridgeId !== null) return undefined;
  for (const bridge of bridges) {
    const peer = bridge.peers.find(item => peerMatches(node, item));
    if (peer) return peer;
  }
  return undefined;
}

export function peerForLive(node: ExecutionNode, live: { bridges: readonly BridgeView[] } | null): LivePeer | undefined {
  return live ? peerFor(node, live.bridges) : undefined;
}

export function linkKind(node: ExecutionNode, live: { bridges: readonly BridgeView[] } | null): LinkKind {
  if (node.isLocal || node.trustState !== "active") return "offline";
  if (!live) return "offline";
  const owner = bridgeFor(node, live.bridges);
  if (!owner || owner.state !== "online") return "offline";
  const peer = peerFor(node, live.bridges);
  if (!peer || peer.status !== "Alive") return "offline";
  const kind = peer.selectedPath?.kind;
  if (kind === "direct_ipv4" || kind === "direct_ipv6") return "p2p";
  if (kind === "bridge") return "bridge";
  return "online";
}

/** Every remote node whose owning Bridge is offline or whose peer is not alive. */
export function offlineNodeIds(nodes: readonly ExecutionNode[], bridges: readonly BridgeView[]): ReadonlySet<string> {
  return new Set(nodes.filter(node => {
    if (node.isLocal) return false;
    if (node.trustState !== "active") return true;
    const owner = bridgeFor(node, bridges);
    if (!owner || owner.state !== "online") return true;
    const peer = peerFor(node, bridges);
    return !peer || peer.status !== "Alive";
  }).map(node => node.nodeId));
}
