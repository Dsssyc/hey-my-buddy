import { Laptop, LayoutGrid, Minus, Plus, Server } from "lucide-react";
import { useEffect, useId, useMemo, useRef, useState, type FocusEvent, type KeyboardEvent, type PointerEvent, type ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { Button } from "../components/ui/button";
import { Hint } from "../components/hint";
import { BRIDGE, JOIN, LOCAL, cardSize, meshLayout, type Card, type Edge, type Point } from "./layout";

type CanvasProps = {
  cards: Card[];
  configured: boolean;
  bridgeHost: string | null;
  bridgeOnline: boolean;
  selected: string;
  onSelect: (id: string) => void;
  active: boolean;
};

const origin = { x: 0, y: 0 };
const initialCamera = { zoom: 1, pan: origin, fit: false };
const hubShape = "-84,-22 -72,-34 72,-34 84,-22 84,22 72,34 -72,34 -84,22";
const hubHalo = "-91,-26 -76,-41 76,-41 91,-26 91,26 76,41 -76,41 -91,26";

function PlatformIcon({ platform = "" }: { platform?: string }) {
  const os = platform.toLowerCase();
  const Icon = os.includes("win") && os !== "darwin" ? LayoutGrid : os === "darwin" || os.startsWith("mac") ? Laptop : Server;
  return <Icon size={18} strokeWidth={1.55} aria-hidden="true" />;
}

function NodeCard({ card, motion }: { card: Card; motion: boolean }) {
  const { width, height } = cardSize(card.kind);
  const busy = card.inbound || card.outbound;
  return <>
    {card.kind === "pending" && motion && <rect className="mesh-sas-ring" x={-width / 2 - 5} y={-height / 2 - 5}
      width={width + 10} height={height + 10} rx={6} fill="none" stroke="currentColor" aria-hidden="true" />}
    <rect data-mesh-frame className="mesh-node-frame" x={-width / 2} y={-height / 2} width={width} height={height} rx={6} />
    <line x1={-width / 2 + 1.5} x2={-width / 2 + 1.5} y1={-height / 2 + 11} y2={height / 2 - 11}
      stroke="currentColor" strokeWidth={3} />
    <foreignObject x={-width / 2} y={-height / 2} width={width} height={height} aria-hidden="true">
      <div className="mesh-node-content">
        <div className="mesh-node-identity">
          <PlatformIcon platform={card.platform} />
          <div className="mesh-node-name">
            <div><strong>{card.title}</strong><span>{card.tag}</span></div>
            <p>{card.subtitle}</p>
          </div>
        </div>
        {card.detail && <div className="mesh-node-detail">
          {busy && <i className={motion ? "mesh-breathe" : undefined} />}
          <span>{card.detail}</span>
          {card.enabled && <small>{card.enabled}</small>}
        </div>}
      </div>
    </foreignObject>
  </>;
}

function LinkEdge({ edge, card, motion, glow }: { edge: Edge; card: Card; motion: boolean; glow: string }) {
  const { pill, kind } = edge;
  const packet = (returning: boolean) => <circle r={returning ? 2.7 : 3.3} fill="currentColor" filter={`url(#${glow})`}>
    <animateMotion path={edge.packetPath} dur={kind === "bridge" ? "3.6s" : "2.35s"} repeatCount="indefinite"
      {...(returning ? { keyPoints: "1;0", keyTimes: "0;1", calcMode: "linear", begin: ".65s" } : {})} />
  </circle>;
  const activeLink = motion && (kind === "p2p" || kind === "bridge");
  return <g data-mesh-kind={kind} aria-hidden="true">
    {kind === "p2p" && <path className="mesh-link-glow" d={edge.curve.d} />}
    <path className="mesh-link" data-link={kind} data-peer={edge.id} d={edge.curve.d} />
    {activeLink && card.outbound && packet(false)}
    {activeLink && card.inbound && packet(true)}
    {pill && <g data-mesh-pill transform={`translate(${pill.x} ${pill.y})`}>
      <rect x={-pill.width / 2} y={-pill.height / 2} width={pill.width} height={pill.height} rx={3} />
      <circle cx={-pill.width / 2 + 10} r={2.6} fill="currentColor" />
      <text x={-pill.width / 2 + 18} y={3.6}>{pill.text}</text>
    </g>}
  </g>;
}

type Drag = { pointer: number; id: string | null; start: Point; offset: Point; moved: boolean };

export function MeshCanvas({ cards, configured, bridgeHost, bridgeOnline, selected, onSelect, active }: CanvasProps) {
  const { t } = useTranslation("nodes");
  const svg = useRef<SVGSVGElement>(null);
  const drag = useRef<Drag | null>(null);
  const [offsets, setOffsets] = useState<Record<string, Point>>({});
  const [camera, setCamera] = useState(initialCamera);
  const [viewport, setViewport] = useState({ width: 0, height: 0 });
  useEffect(() => {
    if (!svg.current || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(([entry]) => {
      const { width, height } = entry.contentRect;
      if (width && height) setViewport(previous => previous.width === width && previous.height === height ? previous : { width, height });
    });
    observer.observe(svg.current);
    return () => observer.disconnect();
  }, []);
  const [reduced, setReduced] = useState(() => window.matchMedia?.("(prefers-reduced-motion: reduce)").matches ?? false);
  useEffect(() => {
    const query = window.matchMedia?.("(prefers-reduced-motion: reduce)");
    if (!query) return;
    const update = () => setReduced(query.matches);
    query.addEventListener("change", update);
    return () => query.removeEventListener("change", update);
  }, []);
  const motion = active && !reduced;
  const ids = useId();
  const localAura = `${ids}-local`, bridgeAura = `${ids}-bridge`, glow = `${ids}-packet`;
  const base = useMemo(() => meshLayout(cards, configured), [cards, configured]);
  const layout = Object.keys(offsets).length ? meshLayout(cards, configured, offsets) : base;
  const home = base.positions[LOCAL];
  const compact = viewport.width > 0 && viewport.width < 560;
  const width = viewport.width / .84, height = viewport.height / .84;
  const frame = compact && !camera.fit
    ? { x: home.x - width / 2, y: home.y - height / 2 - 28, width, height }
    : base.bounds;
  const center = { x: frame.x + frame.width / 2, y: frame.y + frame.height / 2 };
  const cardsById = new Map(cards.map(card => [card.id, card]));
  const { positions, edges, trunk } = layout;
  const local = positions[LOCAL], bridge = positions[BRIDGE];
  const hasRelay = edges.some(edge => edge.kind === "bridge");
  const scale = viewport.width > 0 ? Math.min(viewport.width / frame.width, viewport.height / frame.height) : 1;
  const zoom = (by: number) => setCamera(previous => ({ ...previous, zoom: Math.max(0.45, Math.min(Math.max(3.5, 1.5 / scale), previous.zoom + by)) }));
  const reset = () => { setCamera(initialCamera); setOffsets({}); };

  function svgPoint(x: number, y: number) {
    const matrix = svg.current!.getScreenCTM();
    return matrix ? new DOMPoint(x, y).matrixTransform(matrix.inverse()) : { x, y };
  }

  function startDrag(event: PointerEvent<SVGSVGElement>) {
    if (!event.isPrimary || event.button !== 0) return;
    drag.current = null;
    const item = (event.target as Element).closest("[data-mesh-target]");
    const id = item?.getAttribute("data-mesh-target") ?? null;
    if (id === JOIN || id === BRIDGE && !configured) return;
    drag.current = { pointer: event.pointerId, id, start: { x: event.clientX, y: event.clientY },
      offset: id ? offsets[id] ?? origin : camera.pan, moved: false };
  }

  function move(event: PointerEvent<SVGSVGElement>) {
    const current = drag.current;
    if (!current || current.pointer !== event.pointerId) return;
    if (!current.moved && Math.hypot(event.clientX - current.start.x, event.clientY - current.start.y) < 4) return;
    const start = svgPoint(current.start.x, current.start.y);
    const point = svgPoint(event.clientX, event.clientY);
    const x = point.x - start.x, y = point.y - start.y;
    if (!current.moved) event.currentTarget.setPointerCapture(event.pointerId);
    current.moved = true;
    if (current.id) {
      const delta = (value: number) => Math.min(29, Math.max(-29, value));
      setOffsets(previous => ({ ...previous, [current.id!]: {
        x: delta(current.offset.x + x / camera.zoom), y: delta(current.offset.y + y / camera.zoom),
      } }));
    } else {
      setCamera(previous => ({ ...previous, pan: { x: current.offset.x + x, y: current.offset.y + y } }));
    }
  }

  function finishDrag(event: PointerEvent<SVGSVGElement>) {
    if (drag.current?.pointer === event.pointerId) drag.current.pointer = -1;
  }

  function keys(event: KeyboardEvent<SVGSVGElement>) {
    if (event.target !== event.currentTarget) return;
    const arrows: Record<string, Point> = { ArrowLeft: { x: 44, y: 0 }, ArrowRight: { x: -44, y: 0 },
      ArrowUp: { x: 0, y: 44 }, ArrowDown: { x: 0, y: -44 } };
    const by = arrows[event.key];
    if (by) {
      event.preventDefault();
      setCamera(previous => ({ ...previous, pan: { x: previous.pan.x + by.x, y: previous.pan.y + by.y } }));
    }
  }

  function reveal(event: FocusEvent<SVGGElement>) {
    const item = event.currentTarget.getBoundingClientRect(), canvas = svg.current!.getBoundingClientRect();
    if (item.left >= canvas.left && item.right <= canvas.right && item.top >= canvas.top && item.bottom <= canvas.bottom) return;
    const from = svgPoint((item.left + item.right) / 2, (item.top + item.bottom) / 2);
    setCamera(previous => ({ ...previous, pan: { x: previous.pan.x + center.x - from.x, y: previous.pan.y + center.y - from.y } }));
  }

  function target(id: string, point: Point, label: string, kind: string, children: ReactNode) {
    return <g key={id} data-mesh-target={id} data-mesh-kind={kind} data-selected={selected === id}
      role="button" tabIndex={0} aria-label={label} aria-pressed={selected === id} transform={`translate(${point.x} ${point.y})`}
      onFocus={reveal} onClick={() => { if (!drag.current?.moved) onSelect(id); }}
      onKeyDown={event => {
        if (event.key === "Enter" || event.key === " ") { event.preventDefault(); onSelect(id); }
      }}>
      {children}
    </g>;
  }

  return <>
    <svg ref={svg} className="mesh-canvas" aria-label={t("canvas")} tabIndex={0} onKeyDown={keys}
      viewBox={`${frame.x} ${frame.y} ${frame.width} ${frame.height}`}
      onPointerDown={startDrag} onPointerMove={move} onPointerUp={finishDrag} onPointerCancel={finishDrag}>
      <defs>
        <filter id={glow} x="-80%" y="-80%" width="260%" height="260%">
          <feGaussianBlur stdDeviation="2.5" result="blur" /><feMerge><feMergeNode in="blur" /><feMergeNode in="SourceGraphic" /></feMerge>
        </filter>
        <radialGradient id={localAura}><stop stopColor="var(--live)" stopOpacity=".16" /><stop offset="100%" stopColor="var(--live)" stopOpacity="0" /></radialGradient>
        <radialGradient id={bridgeAura}><stop stopColor="var(--mesh-bridge)" stopOpacity=".14" /><stop offset="100%" stopColor="var(--mesh-bridge)" stopOpacity="0" /></radialGradient>
      </defs>
      <g data-mesh-camera transform={`translate(${camera.pan.x + center.x * (1 - camera.zoom)} ${camera.pan.y + center.y * (1 - camera.zoom)}) scale(${camera.zoom})`}>
        <circle cx={local.x} cy={local.y} r={configured ? 150 : 140} fill={`url(#${localAura})`} pointerEvents="none" />
        {configured ? <>
          <circle cx={bridge.x} cy={bridge.y} r={108} fill={`url(#${bridgeAura})`} pointerEvents="none" />
          {hasRelay && <path className="mesh-link" data-link="bridge-uplink" data-mesh-kind="bridge" d={trunk.d} aria-hidden="true" />}
          {edges.map(edge => <LinkEdge key={edge.id} edge={edge} card={cardsById.get(edge.id)!} motion={motion} glow={glow} />)}
        </> : <g className="mesh-ghost-guides" aria-hidden="true">
          <circle r={195} />
          <line x1={local.x} y1={local.y - 46} x2={bridge.x} y2={bridge.y + 34} />
          <line x1={local.x + 108} y1={local.y} x2={163} y2={0} />
        </g>}
        {target(LOCAL, local, `${cards[0].title} · ${t("local")}`, "local", <NodeCard card={cards[0]} motion={motion} />)}
        {target(BRIDGE, bridge, configured ? t("bridge") : t("connectBridge"), configured ? "bridge" : "ghost", <>
          {configured && <polygon className="mesh-hub-halo" points={hubHalo} />}
          <polygon data-mesh-frame className="mesh-hub-frame" points={hubShape} />
          <g transform="translate(-58 0)" fill="none" stroke="currentColor" strokeWidth={1.35} aria-hidden="true">
            <circle r={9} /><ellipse rx={4.2} ry={9} /><line x1={-9} x2={9} />
          </g>
          <foreignObject x={-38} y={-20} width={112} height={40} aria-hidden="true">
            <div className="mesh-hub-copy">
              <strong>{t("bridge")}</strong>
              <span>{configured ? bridgeHost ?? t(bridgeOnline ? "online" : "offline") : t("connectBridge")}</span>
            </div>
          </foreignObject>
        </>)}
        {configured ? cards.slice(1).map(card =>
          target(card.id, positions[card.id], `${card.title} · ${card.tag}`, card.kind, <NodeCard card={card} motion={motion} />))
          : target(JOIN, { x: 242, y: 0 }, t("join"), "ghost", <>
            <rect data-mesh-frame className="mesh-node-frame" x={-79} y={-28} width={158} height={56} rx={6} />
            <text className="mesh-ghost-title" textAnchor="middle" y={-3}>{t("join")}</text>
            <text className="mesh-ghost-link" textAnchor="middle" y={14}>hmb-mesh:// · hmb-pair://</text>
          </>)}
      </g>
    </svg>
    <div className="mesh-footer">
      <div className="mesh-zoom" role="group" aria-label={t("viewControls")}>
        <Hint text={t("zoomOut")}><Button variant="ghost" size="icon-sm" aria-label={t("zoomOut")} onClick={() => zoom(-0.2)}><Minus /></Button></Hint>
        <output aria-label={t("zoom")}>{Math.round(camera.zoom * 100)}%</output>
        <Hint text={t("zoomIn")}><Button variant="ghost" size="icon-sm" aria-label={t("zoomIn")} onClick={() => zoom(0.2)}><Plus /></Button></Hint>
        {compact && <Button variant="ghost" size="sm" onClick={() => setCamera({ ...initialCamera, fit: true })}>{t("fitView")}</Button>}
        <Button variant="ghost" size="sm" onClick={reset}>{t("resetView")}</Button>
      </div>
      <p>{t("canvasHint")}</p>
    </div>
  </>;
}
