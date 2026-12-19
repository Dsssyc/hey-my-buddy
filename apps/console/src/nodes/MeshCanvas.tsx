import {
  Background, BackgroundVariant, ReactFlow, ReactFlowProvider,
  useNodesState, useReactFlow, useViewport,
} from "@xyflow/react";
import "@xyflow/react/dist/style.css";
import { Maximize2, Minus, Plus, RotateCcw } from "lucide-react";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { Hint } from "../components/hint";
import { Button } from "../components/ui/button";
import type { BridgeView } from "../types";
import { BRIDGE, JOIN, LOCAL, NODE_SIZES, bridgeNodeId, cardSize, initialPositions, isBridgeNodeId, type Card, type Point } from "./layout";
import { edgeTypes, type MeshFlowEdge } from "./MeshEdge";
import { nodeTypes, type MeshFlowNode } from "./MeshNodes";

type CanvasProps = {
  cards: Card[];
  bridges: readonly BridgeView[];
  selected: string;
  onSelect: (id: string) => void;
  active: boolean;
};

function buildNodes(
  cards: Card[],
  bridges: readonly BridgeView[],
  selected: string,
  motion: boolean,
  onSelect: (id: string) => void,
  positions: Record<string, Point>,
  t: ReturnType<typeof useTranslation<"nodes">>["t"],
): MeshFlowNode[] {
  const local = cards[0];
  const nodes: MeshFlowNode[] = [{
    id: LOCAL,
    type: "meshCard",
    position: positions[LOCAL] ?? { x: 0, y: 0 },
    initialWidth: NODE_SIZES.local.width,
    initialHeight: NODE_SIZES.local.height,
    draggable: true,
    data: {
      targetId: LOCAL,
      card: local,
      label: `${local.title} · ${t("local")}`,
      selected: selected === LOCAL,
      motion,
      onSelect,
    },
  }];
  if (!bridges.length) {
    nodes.push({
      id: BRIDGE,
      type: "meshBridge",
      position: positions[BRIDGE] ?? { x: 0, y: -158 },
      initialWidth: NODE_SIZES.bridge.width,
      initialHeight: NODE_SIZES.bridge.height,
      draggable: false,
      data: {
        targetId: BRIDGE,
        title: t("bridge"),
        subtitle: t("connectBridge"),
        configured: false,
        online: false,
        label: t("connectBridge"),
        bridgeId: null,
        selected: selected === BRIDGE,
        onSelect,
      },
    }, {
      id: JOIN,
      type: "meshGhost",
      position: positions[JOIN] ?? { x: 274, y: 0 },
      initialWidth: NODE_SIZES.join.width,
      initialHeight: NODE_SIZES.join.height,
      draggable: false,
      data: {
        targetId: JOIN,
        title: t("join"),
        subtitle: "hmb-pair://…",
        label: t("join"),
        selected: selected === JOIN,
        onSelect,
      },
    });
    return nodes;
  }

  for (const bridge of bridges) {
    const id = bridgeNodeId(bridge.bridgeId);
    const host = bridge.bridgeUrl?.replace(/^https?:\/\//, "") ?? null;
    const title = bridge.label || t("bridge");
    nodes.push({
      id,
      type: "meshBridge",
      position: positions[id] ?? { x: 0, y: -158 },
      initialWidth: NODE_SIZES.bridge.width,
      initialHeight: NODE_SIZES.bridge.height,
      draggable: true,
      data: {
        targetId: id,
        title,
        subtitle: host ?? t(bridge.state),
        configured: true,
        online: bridge.state === "online",
        label: bridge.label ? `${bridge.label} · ${t("bridge")}` : t("bridge"),
        bridgeId: bridge.bridgeId,
        selected: selected === id,
        onSelect,
      },
    });
  }

  for (const card of cards.slice(1)) {
    const size = cardSize(card.kind);
    nodes.push({
      id: card.id,
      type: "meshCard",
      position: positions[card.id] ?? { x: 240, y: 0 },
      initialWidth: size.width,
      initialHeight: size.height,
      draggable: true,
      data: {
        targetId: card.id,
        card,
        label: `${card.title} · ${card.tag}`,
        selected: selected === card.id,
        motion,
        onSelect,
      },
    });
  }
  return nodes;
}

function buildEdges(cards: Card[], bridges: readonly BridgeView[], motion: boolean): MeshFlowEdge[] {
  if (!bridges.length) {
    return [
      { id: "ghost-bridge", source: LOCAL, target: BRIDGE, type: "meshEdge", data: { kind: "ghost", motion: false, bend: 0 } },
      { id: "ghost-join", source: LOCAL, target: JOIN, type: "meshEdge", data: { kind: "ghost", motion: false, bend: 0 } },
    ];
  }
  const hubIds = bridges.map(bridge => bridgeNodeId(bridge.bridgeId));
  const remotes = cards.slice(1);
  const edges: MeshFlowEdge[] = bridges.map(bridge => ({
    id: `bridge-uplink:${bridge.bridgeId}`,
    source: LOCAL,
    target: bridgeNodeId(bridge.bridgeId),
    type: "meshEdge",
    data: { kind: "bridge-uplink", motion: motion && bridge.state === "online", bend: -0.05 },
  }));
  for (const card of remotes) {
    const kind = card.kind === "local" ? "online" : card.kind;
    const owner = card.owner ?? (kind === "bridge" ? hubIds[0]! : LOCAL);
    const fromBridge = isBridgeNodeId(owner);
    edges.push({
      id: `edge:${card.id}`,
      source: fromBridge ? owner : LOCAL,
      target: card.id,
      type: "meshEdge",
      data: {
        kind,
        peerId: card.id,
        label: card.edgeLabel,
        outbound: card.outbound,
        inbound: card.inbound,
        motion,
        bend: fromBridge ? -0.08 : 0.08,
      },
    });
  }
  return edges;
}

function MeshFooter({ onReset }: { onReset: () => void }) {
  const { t } = useTranslation("nodes");
  const { zoomIn, zoomOut, fitView } = useReactFlow();
  const { zoom } = useViewport();
  return <div className="mesh-footer">
    <div className="mesh-zoom" role="group" aria-label={t("viewControls")}>
      <Hint text={t("zoomOut")}>
        <Button variant="ghost" size="icon-sm" aria-label={t("zoomOut")} onClick={() => void zoomOut({ duration: 150 })}>
          <Minus aria-hidden="true" />
        </Button>
      </Hint>
      <output aria-label={t("zoom")}>{Math.round(zoom * 100)}%</output>
      <Hint text={t("zoomIn")}>
        <Button variant="ghost" size="icon-sm" aria-label={t("zoomIn")} onClick={() => void zoomIn({ duration: 150 })}>
          <Plus aria-hidden="true" />
        </Button>
      </Hint>
      <Button variant="ghost" size="sm" onClick={() => void fitView({ padding: 0.22, maxZoom: 1, duration: 200 })}>
        <Maximize2 size={13} aria-hidden="true" />{t("fitView")}
      </Button>
      <Button variant="ghost" size="sm" onClick={onReset}>
        <RotateCcw size={13} aria-hidden="true" />{t("resetView")}
      </Button>
    </div>
    <p>{t("canvasHint")}</p>
  </div>;
}

function MeshFlowCanvas({ cards, bridges, selected, onSelect, active }: CanvasProps) {
  const { t } = useTranslation("nodes");
  const { fitView } = useReactFlow();
  const [reduced, setReduced] = useState(() => window.matchMedia?.("(prefers-reduced-motion: reduce)").matches ?? false);
  useEffect(() => {
    const query = window.matchMedia?.("(prefers-reduced-motion: reduce)");
    if (!query) return;
    const update = () => setReduced(query.matches);
    query.addEventListener("change", update);
    return () => query.removeEventListener("change", update);
  }, []);
  const motion = active && !reduced;
  const hubs = useMemo(() => bridges.map(bridge => bridgeNodeId(bridge.bridgeId)), [bridges]);
  const modeKey = hubs.join("|");

  // Deterministic initial placement is keyed by membership & mode; user drags are never overwritten on live telemetry ticks.
  const defaults = useMemo(() => initialPositions(cards, hubs), [cards, hubs]);
  const initialNodes = useMemo(() =>
    buildNodes(cards, bridges, selected, motion, onSelect, defaults, t), []);
  const [nodes, setNodes, onNodesChange] = useNodesState<MeshFlowNode>(initialNodes);
  const previousMode = useRef(modeKey);

  useEffect(() => {
    const modeChanged = previousMode.current !== modeKey;
    previousMode.current = modeKey;
    setNodes(current => {
      const preserved: Record<string, Point> = modeChanged ? defaults : { ...defaults };
      if (!modeChanged) {
        for (const node of current) preserved[node.id] = node.position;
      }
      return buildNodes(cards, bridges, selected, motion, onSelect, preserved, t);
    });
    if (modeChanged) {
      requestAnimationFrame(() => void fitView({ padding: 0.22, maxZoom: 1, duration: 220 }));
    }
  }, [cards, bridges, selected, motion, onSelect, defaults, t, setNodes, fitView, modeKey]);

  const edges = useMemo(() => buildEdges(cards, bridges, motion), [cards, bridges, motion]);

  const reset = useCallback(() => {
    const fresh = initialPositions(cards, hubs);
    setNodes(buildNodes(cards, bridges, selected, motion, onSelect, fresh, t));
    requestAnimationFrame(() => void fitView({ padding: 0.22, maxZoom: 1, duration: 220 }));
  }, [cards, bridges, selected, motion, onSelect, t, setNodes, fitView, hubs]);

  return <>
    <div className="mesh-canvas mesh-canvas-shell" data-slot="mesh-canvas">
      <ReactFlow
        nodes={nodes}
        edges={edges}
        nodeTypes={nodeTypes}
        edgeTypes={edgeTypes}
        onNodesChange={onNodesChange}
        onNodeClick={(_event, node) => onSelect(node.id)}
        fitView
        fitViewOptions={{ padding: 0.22, maxZoom: 1 }}
        minZoom={0.35}
        maxZoom={2.5}
        zoomOnScroll
        panOnDrag
        nodesDraggable
        nodesConnectable={false}
        elementsSelectable={false}
        proOptions={{ hideAttribution: true }}
        aria-label={t("canvas")}
      >
        <Background variant={BackgroundVariant.Dots} gap={24} size={1.2} color="color-mix(in srgb, var(--ink) 14%, transparent)" />
      </ReactFlow>
    </div>
    <MeshFooter onReset={reset} />
  </>;
}

export function MeshCanvas(props: CanvasProps) {
  return <ReactFlowProvider><MeshFlowCanvas {...props} /></ReactFlowProvider>;
}
