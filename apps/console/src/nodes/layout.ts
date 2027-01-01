import type { LinkKind } from "./topology";

export const BRIDGE = "bridge";
export const LOCAL = "local";
export const JOIN = "join";
export const bridgeNodeId = (bridgeId: string) => `bridge:${bridgeId}`;
export const isBridgeNodeId = (id: string) => id.startsWith("bridge:");
export type Point = { x: number; y: number };
export type Extent = { width: number; height: number };

export type CardKind = "local" | LinkKind;
export type Card = {
  id: string;
  kind: CardKind;
  title: string;
  platform?: string;
  subtitle: string;
  tag: string;
  detail?: string;
  warning?: string;
  enabled?: string;
  edgeLabel?: string;
  outbound?: boolean;
  inbound?: boolean;
  /** The Bridge hub (`bridge:<id>`) this remote node belongs to, independent of active transport. */
  hubId?: string;
};

export const NODE_SIZES = {
  local: { width: 224, height: 94 },
  bridge: { width: 178, height: 74 },
  remote: { width: 216, height: 88 },
  join: { width: 184, height: 66 },
} as const;

export function cardSize(kind: CardKind | "bridge-hub" | "join"): Extent {
  if (kind === "local") return NODE_SIZES.local;
  if (kind === "bridge-hub") return NODE_SIZES.bridge;
  if (kind === "join") return NODE_SIZES.join;
  return NODE_SIZES.remote;
}

const compareId = (a: Card, b: Card) => a.id < b.id ? -1 : a.id === b.id ? 0 : 1;

function topLeft(center: Point, size: Extent): Point {
  return { x: Math.round(center.x - size.width / 2), y: Math.round(center.y - size.height / 2) };
}

/**
 * Deterministic initial top-left positions for React Flow nodes.
 * Once mounted, users can freely drag any node anywhere on the canvas.
 */
export function initialPositions(cards: Card[], hubs: readonly string[]): Record<string, Point> {
  if (!hubs.length) {
    return {
      [LOCAL]: topLeft({ x: 0, y: 0 }, NODE_SIZES.local),
      [BRIDGE]: topLeft({ x: 0, y: -158 }, NODE_SIZES.bridge),
      [JOIN]: topLeft({ x: 274, y: 0 }, NODE_SIZES.join),
    };
  }

  const peerGap = 118;
  const hubSet = new Set(hubs);
  const byHub = new Map<string, Card[]>(hubs.map(id => [id, []]));
  const unowned: Card[] = [];
  for (const card of [...cards].sort(compareId)) {
    if (card.kind === "local") continue;
    if (card.hubId && hubSet.has(card.hubId)) byHub.get(card.hubId)!.push(card);
    else unowned.push(card);
  }

  if (hubs.length === 1) {
    const hubId = hubs[0]!;
    const peers = byHub.get(hubId)!;
    const baselineY = 46;
    const localCenter: Point = { x: -300, y: baselineY };
    const positions: Record<string, Point> = {
      [LOCAL]: topLeft(localCenter, NODE_SIZES.local),
      [hubId]: topLeft({ x: 0, y: -128 }, NODE_SIZES.bridge),
    };
    peers.forEach((card, index) => {
      const y = baselineY + (index - (peers.length - 1) / 2) * peerGap;
      positions[card.id] = topLeft({ x: 300, y }, cardSize(card.kind));
    });
    unowned.forEach((card, index) => {
      positions[card.id] = topLeft({ x: localCenter.x, y: localCenter.y + 132 + index * peerGap }, cardSize(card.kind));
    });
    return positions;
  }

  const bandGap = 48;
  const localCenter: Point = { x: -290, y: 0 };
  const bridgeX = -20;
  const remoteX = 345;
  const positions: Record<string, Point> = { [LOCAL]: topLeft(localCenter, NODE_SIZES.local) };
  const bands = hubs.map(id => {
    const list = byHub.get(id)!;
    const height = list.length <= 1 ? 184 : Math.max(184, 108 + (list.length - 1) * peerGap + 48);
    return { id, list, height };
  });
  const totalHeight = bands.reduce((sum, band) => sum + band.height, 0) + Math.max(0, bands.length - 1) * bandGap;
  let cursor = -totalHeight / 2;

  for (const { id, list, height } of bands) {
    const top = cursor;
    const bottom = cursor + height;
    const center = (top + bottom) / 2;
    cursor = bottom + bandGap;
    const upper = center <= 0;
    // Place each Bridge toward the outer vertical edge of its band so direct P2P links from Local stay clear of the hub.
    const hubY = upper ? top + NODE_SIZES.bridge.height / 2 + 4 : bottom - NODE_SIZES.bridge.height / 2 - 4;
    positions[id] = topLeft({ x: bridgeX, y: hubY }, NODE_SIZES.bridge);
    if (list.length === 1) {
      const peerY = upper ? bottom - 48 : top + 48;
      positions[list[0]!.id] = topLeft({ x: remoteX, y: peerY }, cardSize(list[0]!.kind));
    } else {
      list.forEach((card, index) => {
        const y = upper ? top + 108 + index * peerGap : bottom - 108 - index * peerGap;
        positions[card.id] = topLeft({ x: remoteX, y }, cardSize(card.kind));
      });
    }
  }

  unowned.forEach((card, index) => {
    positions[card.id] = topLeft({ x: localCenter.x, y: localCenter.y + 132 + index * peerGap }, cardSize(card.kind));
  });
  return positions;
}
