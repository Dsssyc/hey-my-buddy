import type { ExecutionNode } from "../types";
import type { LivePeer, NodesLive } from "./types";

export function peerFor(node: ExecutionNode, live: NodesLive | null): LivePeer | undefined {
  return live?.network.peers.find(peer => peer.nodeId === node.nodeId
    || (node.relayRoute !== null && peer.relayId === node.relayRoute));
}

export type LinkKind = "p2p" | "bridge" | "offline" | "online";

export function linkKind(node: ExecutionNode, live: NodesLive): LinkKind {
  const peer = peerFor(node, live);
  if (node.trustState === "revoked" || live.network.state === "offline" || peer?.status !== "Alive") return "offline";
  const kind = peer.selectedPath?.kind;
  if (kind === "direct_ipv4" || kind === "direct_ipv6") return "p2p";
  if (kind === "bridge") return "bridge";
  return "online";
}

export function offlineNodeIds(nodes: ExecutionNode[], live: NodesLive | null, networkOffline: boolean): ReadonlySet<string> {
  return new Set(nodes.filter(node => !node.isLocal && (node.trustState === "revoked"
    || (live ? linkKind(node, live) === "offline" : networkOffline))).map(node => node.nodeId));
}

export function sasDigits(code: string) {
  return `${code.slice(0, 3)} ${code.slice(3)}`;
}
