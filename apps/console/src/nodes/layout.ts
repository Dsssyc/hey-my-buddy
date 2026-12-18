import type { LinkKind } from "./topology";

export const BRIDGE = "bridge";
export const LOCAL = "local";
export const JOIN = "join";
export type Point = { x: number; y: number };
type Extent = { width: number; height: number };
type Box = Point & Extent;

export type CardKind = "local" | "discovered" | "pending" | LinkKind;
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

export type Curve = { start: Point; control: Point; end: Point; d: string };
export type Edge = { id: string; kind: Exclude<CardKind, "local">; curve: Curve; packetPath: string; pill?: Box & { text: string } };
type Offsets = Record<string, Point>;

const ROOM = 14;
const pillHeight = 22;

export function cardSize(kind: CardKind): Extent {
  if (kind === "local") return { width: 216, height: 92 };
  if (kind === "discovered") return { width: 176, height: 68 };
  return { width: 210, height: 84 };
}

function cardBox(card: Card, position: Point): Box {
  return { ...position, ...cardSize(card.kind) };
}

function overlaps(a: Box, b: Box, gap = ROOM) {
  return Math.abs(a.x - b.x) < (a.width + b.width) / 2 + gap
    && Math.abs(a.y - b.y) < (a.height + b.height) / 2 + gap;
}

function offset(point: Point, by?: Point): Point {
  return by ? { x: point.x + by.x, y: point.y + by.y } : point;
}

const radians = (degrees: number) => degrees * Math.PI / 180;
type RemoteCard = Card & { kind: Exclude<CardKind, "local"> };
const homes: Record<RemoteCard["kind"], { angle: number; radius: number }> = {
  discovered: { angle: -189, radius: 284 }, bridge: { angle: 19, radius: 316 },
  p2p: { angle: 6, radius: 439 }, online: { angle: 29, radius: 360 },
  pending: { angle: 42, radius: 312 }, offline: { angle: 110, radius: 194 },
};
const compareId = (a: Card, b: Card) => a.id < b.id ? -1 : a.id === b.id ? 0 : 1;

/**
 * The bridge and local fans open away from their connecting path. Each curve
 * stays inside its own angular sector, even when card clearance extends a spoke.
 */
function fan(center: Point, cards: RemoteCard[], min: number, max: number, occupied: Box[]) {
  if (!cards.length) return [];
  const sorted = [...cards].sort((a, b) => homes[a.kind].angle - homes[b.kind].angle || compareId(a, b));
  const gap = sorted.length > 1 ? Math.min(30, (max - min) / (sorted.length - 1)) : 30;
  const bend = Math.min(.09, Math.tan(radians(gap / 3)) / 2);
  const room = sorted.length > 5 ? 248 / (2 * Math.sin(radians(gap / 2))) : 0;
  let previous = min - gap;
  return sorted.map((card, i) => {
    const preferred = homes[card.kind];
    previous = Math.min(max - (sorted.length - 1 - i) * gap, Math.max(previous + gap, preferred.angle));
    const angle = radians(previous);
    const pointAt = (radius: number) => ({ x: center.x + Math.cos(angle) * radius, y: center.y + Math.sin(angle) * radius });
    let radius = Math.max(preferred.radius, room);
    let home = pointAt(radius);
    while (occupied.some(box => overlaps(box, cardBox(card, home)))) home = pointAt(radius += 48);
    occupied.push(cardBox(card, home));
    return { card, home, bend };
  });
}

function curve(start: Point, end: Point, bend = -0.08): Curve {
  const dx = end.x - start.x, dy = end.y - start.y;
  const control = { x: (start.x + end.x) / 2 - dy * bend, y: (start.y + end.y) / 2 + dx * bend };
  return { start, control, end, d: `M ${start.x} ${start.y} Q ${control.x} ${control.y} ${end.x} ${end.y}` };
}

function at({ start, control, end }: Curve, t: number): Point {
  const u = 1 - t;
  return { x: u * u * start.x + 2 * u * t * control.x + t * t * end.x,
    y: u * u * start.y + 2 * u * t * control.y + t * t * end.y };
}

function placePill(text: string, path: Curve, occupied: Box[]): NonNullable<Edge["pill"]> {
  const width = Math.ceil(text.length * 6.5 + 26);
  const boxAt = (point: Point) => ({ ...point, width, height: pillHeight, text });
  for (const t of [0.57, 0.68, 0.46, 0.74, 0.37, 0.81, 0.3]) {
    const box = boxAt(at(path, t));
    if (!occupied.some(other => overlaps(other, box, 7))) return box;
  }
  // Dragging can squeeze a spoke. Search the surrounding space in order of
  // distance from the midpoint, reserving each pill before placing the next.
  const anchor = at(path, 0.57);
  for (let radius = 24; ; radius += 24) {
    for (let step = 0; step < 8; step++) {
      const angle = radians(step * 45);
      const box = boxAt({ x: anchor.x + radius * Math.cos(angle), y: anchor.y + radius * Math.sin(angle) });
      if (!occupied.some(other => overlaps(other, box, 7))) return box;
    }
  }
}

export function meshLayout(cards: Card[], configured: boolean, offsets: Offsets = {}) {
  const local = cards[0];
  const l = configured ? { x: -210, y: 22 } : { x: 0, y: 0 };
  const hub = configured ? { x: -26, y: -172 } : { x: 0, y: -154 };
  const bridgeBox = (point: Point) => ({ ...point, width: 182, height: 82 });
  const remote = configured ? cards.filter((card): card is RemoteCard => card.kind !== "local") : [];
  const upperCards = remote.filter(card => card.kind === "bridge" || card.kind === "discovered");
  const upperBoxes = [bridgeBox(hub)];
  const lowerBoxes = [cardBox(local, l)];
  const upper = fan(hub, upperCards, -190, 19, upperBoxes);
  const lower = fan(l, remote.filter(card => card.kind !== "bridge" && card.kind !== "discovered"), 6, 141, lowerBoxes);

  // Move the entire bridge fan up as necessary so its curves and cards
  // remain above the local fan even when the graph gains many peers.
  const upperEnd = Math.max(...upperBoxes.map(box => box.y + box.height / 2),
    ...upper.map(({ home, bend }) => curve(hub, home, bend).control.y));
  const lowerStart = Math.min(...lowerBoxes.map(box => box.y - box.height / 2),
    ...lower.map(({ home, bend }) => curve(l, home, -bend).control.y));
  const rise = Math.max(0, upperEnd + ROOM - lowerStart);
  const b = { x: hub.x, y: hub.y - rise };
  const spokes = [...upper.map(spoke => ({ ...spoke, home: { x: spoke.home.x, y: spoke.home.y - rise } })), ...lower];
  const positions: Record<string, Point> = { [LOCAL]: l, [BRIDGE]: b };
  const bounds = new Map<string, Box>([[LOCAL, cardBox(local, l)], [BRIDGE, bridgeBox(b)]]);
  for (const { card, home } of spokes) {
    positions[card.id] = home;
    bounds.set(card.id, cardBox(card, home));
  }
  for (const id of Object.keys(positions)) {
    if (!offsets[id]) continue;
    const moved = offset(positions[id], offsets[id]);
    const frame = { ...bounds.get(id)!, ...moved };
    if ([...bounds].some(([other, box]) => other !== id && overlaps(box, frame))) continue;
    positions[id] = moved;
    bounds.set(id, frame);
  }
  const occupied = [...bounds.values()];
  const localPosition = positions[LOCAL], bridgePosition = positions[BRIDGE];
  const trunk = curve(localPosition, bridgePosition, -0.06);
  const edges: Edge[] = [];
  for (const { card, bend } of spokes) {
    const kind = card.kind;
    const fromBridge = kind === "bridge" || kind === "discovered";
    const spoke = curve(fromBridge ? bridgePosition : localPosition, positions[card.id], fromBridge ? bend : -bend);
    const pill = card.edgeLabel ? placePill(card.edgeLabel, spoke, occupied) : undefined;
    if (pill) occupied.push(pill);
    edges.push({ id: card.id, kind, curve: spoke, pill,
      packetPath: kind === "bridge" ? `${trunk.d} Q ${spoke.control.x} ${spoke.control.y} ${spoke.end.x} ${spoke.end.y}` : spoke.d });
  }
  // Frame the graph with breathing room. The onboarding ring stays centred
  // around the local card instead of allowing its ghost peer to shift the frame.
  const x = Math.min(-432, ...occupied.map(box => box.x - box.width / 2 - 38));
  const y = Math.min(-226, ...occupied.map(box => box.y - box.height / 2 - 22));
  const right = Math.max(432, ...occupied.map(box => box.x + box.width / 2 + 38));
  const bottom = Math.max(configured ? 268 : 226, ...occupied.map(box => box.y + box.height / 2 + 28));
  return { positions, edges, trunk, bounds: { x, y, width: right - x, height: bottom - y } };
}
