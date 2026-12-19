import type { LinkKind } from "./topology";

export const BRIDGE = "bridge";
export const LOCAL = "local";
export const JOIN = "join";
export const bridgeNodeId = (bridgeId: string) => `bridge:${bridgeId}`;
export const isBridgeNodeId = (id: string) => id.startsWith("bridge:");
export type Point = { x: number; y: number };
export type Extent = { width: number; height: number };
type Box = Point & Extent;

export type CardKind = "local" | LinkKind;
export type Card = {
  id: string;
  kind: CardKind;
  title: string;
  platform?: string;
  subtitle: string;
  tag: string;
  detail?: string;
  enabled?: string;
  edgeLabel?: string;
  outbound?: boolean;
  inbound?: boolean;
  /** The node this card attaches to: Local for a direct path, or a Bridge hub. */
  owner?: string;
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
  const hubGap = 184;
  const peerGap = 116;
  const localCenter: Point = { x: -250, y: 0 };
  const hubCenters = hubs.map((id, index) => ({
    id,
    center: { x: 56, y: (index - (hubs.length - 1) / 2) * hubGap },
  }));
  const ownerOf = (card: Card) => card.owner ?? (card.kind === "bridge" ? hubs[0]! : LOCAL);
  const positions: Record<string, Point> = { [LOCAL]: topLeft(localCenter, NODE_SIZES.local) };
  for (const { id, center } of hubCenters) positions[id] = topLeft(center, NODE_SIZES.bridge);
  const groups = new Map<string, Card[]>();
  for (const card of [...cards].sort(compareId)) {
    if (card.kind === "local") continue;
    const owner = ownerOf(card);
    const list = groups.get(owner) ?? [];
    list.push(card);
    groups.set(owner, list);
  }
  for (const [owner, list] of groups) {
    if (owner === LOCAL) {
      list.forEach((card, index) => {
        positions[card.id] = topLeft({ x: localCenter.x, y: localCenter.y + 132 + index * peerGap }, cardSize(card.kind));
      });
    } else {
      const hub = hubCenters.find(item => item.id === owner) ?? hubCenters[0]!;
      list.forEach((card, index) => {
        const y = hub.center.y + (index - (list.length - 1) / 2) * peerGap;
        positions[card.id] = topLeft({ x: hub.center.x + 360, y }, cardSize(card.kind));
      });
    }
  }
  return positions;
}
