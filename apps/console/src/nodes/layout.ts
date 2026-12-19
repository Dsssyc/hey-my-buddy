import type { LinkKind } from "./topology";

export const BRIDGE = "bridge";
export const LOCAL = "local";
export const JOIN = "join";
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

const ROOM = 28;
const radians = (degrees: number) => degrees * Math.PI / 180;
const compareId = (a: Card, b: Card) => a.id < b.id ? -1 : a.id === b.id ? 0 : 1;

function topLeft(center: Point, size: Extent): Point {
  return { x: Math.round(center.x - size.width / 2), y: Math.round(center.y - size.height / 2) };
}

function overlaps(a: Box, b: Box, gap = ROOM) {
  return Math.abs(a.x - b.x) < (a.width + b.width) / 2 + gap
    && Math.abs(a.y - b.y) < (a.height + b.height) / 2 + gap;
}

type RemoteCard = Card & { kind: LinkKind };
const homes: Record<LinkKind, { angle: number; radius: number }> = {
  bridge: { angle: 14, radius: 375 },
  p2p: { angle: 2, radius: 410 },
  online: { angle: 28, radius: 350 },
  offline: { angle: 112, radius: 220 },
};

function fan(center: Point, cards: RemoteCard[], min: number, max: number, occupied: Box[]) {
  if (!cards.length) return [];
  const sorted = [...cards].sort((a, b) => homes[a.kind].angle - homes[b.kind].angle || compareId(a, b));
  const gap = sorted.length > 1 ? Math.min(34, (max - min) / (sorted.length - 1)) : 34;
  const room = sorted.length > 5 ? 264 / (2 * Math.sin(radians(gap / 2))) : 0;
  let previous = min - gap;
  return sorted.map((card, index) => {
    const preferred = homes[card.kind];
    previous = Math.min(max - (sorted.length - 1 - index) * gap, Math.max(previous + gap, preferred.angle));
    const angle = radians(previous);
    const size = cardSize(card.kind);
    const pointAt = (radius: number) => ({
      x: center.x + Math.cos(angle) * radius,
      y: center.y + Math.sin(angle) * radius,
    });
    let radius = Math.max(preferred.radius, room);
    let home = pointAt(radius);
    while (occupied.some(box => overlaps(box, { ...home, ...size }))) home = pointAt(radius += 52);
    occupied.push({ ...home, ...size });
    return { card, home };
  });
}

/**
 * Deterministic initial top-left positions for React Flow nodes.
 * Once mounted, users can freely drag any node anywhere on the canvas.
 */
export function initialPositions(cards: Card[], configured: boolean): Record<string, Point> {
  if (!configured) {
    return {
      [LOCAL]: topLeft({ x: 0, y: 0 }, NODE_SIZES.local),
      [BRIDGE]: topLeft({ x: 0, y: -158 }, NODE_SIZES.bridge),
      [JOIN]: topLeft({ x: 274, y: 0 }, NODE_SIZES.join),
    };
  }
  const localCenter: Point = { x: -210, y: 24 };
  const hubBase: Point = { x: -16, y: -176 };
  const remote = cards.filter((card): card is RemoteCard => card.kind !== "local");
  const upperCards = remote.filter(card => card.kind === "bridge");
  const lowerCards = remote.filter(card => card.kind !== "bridge");
  const upperBoxes: Box[] = [{ ...hubBase, ...NODE_SIZES.bridge }];
  const lowerBoxes: Box[] = [{ ...localCenter, ...NODE_SIZES.local }];
  const upper = fan(hubBase, upperCards, -184, 18, upperBoxes);
  const lower = fan(localCenter, lowerCards, -4, 138, lowerBoxes);
  const upperBottom = Math.max(...upperBoxes.map(box => box.y + box.height / 2));
  const lowerTop = Math.min(...lowerBoxes.map(box => box.y - box.height / 2));
  const rise = Math.max(0, upperBottom + ROOM - lowerTop);
  const hubCenter: Point = { x: hubBase.x, y: hubBase.y - rise };
  const positions: Record<string, Point> = {
    [LOCAL]: topLeft(localCenter, NODE_SIZES.local),
    [BRIDGE]: topLeft(hubCenter, NODE_SIZES.bridge),
  };
  for (const { card, home } of upper) {
    positions[card.id] = topLeft({ x: home.x, y: home.y - rise }, cardSize(card.kind));
  }
  for (const { card, home } of lower) {
    positions[card.id] = topLeft(home, cardSize(card.kind));
  }
  return positions;
}
