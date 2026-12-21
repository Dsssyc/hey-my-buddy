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
import { edgeTypes, type MeshEdgeKind, type MeshFlowEdge } from "./MeshEdge";
import { nodeTypes, type BridgeActivity, type MeshFlowNode } from "./MeshNodes";

type CanvasProps = {
  cards: Card[];
  bridges: readonly BridgeView[];
  selected: string;
  onSelect: (id: string) => void;
  active: boolean;
  signalingBridgeIds?: ReadonlySet<string>;
};

function activityFor(
  bridge: BridgeView,
  peers: readonly Card[],
  signalingBridgeIds: ReadonlySet<string> | undefined,
): BridgeActivity {
  if (bridge.state === "error") return "error";
  if (bridge.state !== "online") return "offline";
  if (peers.some(card => card.kind === "bridge")) return "forwarding";
  if (signalingBridgeIds?.has(bridge.bridgeId) || peers.some(card => card.kind === "online")) return "signaling";
  return "standby";
}

function buildNodes(
  cards: Card[],
  bridges: readonly BridgeView[],
  selected: string,
  motion: boolean,
  onSelect: (id: string) => void,
  positions: Record<string, Point>,
  t: ReturnType<typeof useTranslation<"nodes">>["t"],
  signalingBridgeIds?: ReadonlySet<string>,
): MeshFlowNode[] {
  const local = cards[0];
  const remotes = cards.slice(1);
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
        activity: "offline",
        motion: false,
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
    const peers = remotes.filter(card => card.hubId === id);
    const activity = activityFor(bridge, peers, signalingBridgeIds);
    nodes.push({
      id,
      type: "meshBridge",
      position: positions[id] ?? { x: 0, y: -124 },
      initialWidth: NODE_SIZES.bridge.width,
      initialHeight: NODE_SIZES.bridge.height,
      draggable: true,
      data: {
        targetId: id,
        title,
        subtitle: host ?? t(bridge.state),
        configured: true,
        online: bridge.state === "online",
        activity,
        motion,
        label: bridge.label ? `${bridge.label} · ${t("bridge")}` : t("bridge"),
        bridgeId: bridge.bridgeId,
        selected: selected === id,
        onSelect,
      },
    });
  }

  for (const card of remotes) {
    const size = cardSize(card.kind);
    nodes.push({
      id: card.id,
      type: "meshCard",
      position: positions[card.id] ?? { x: 290, y: 46 },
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

function buildEdges(
  cards: Card[],
  bridges: readonly BridgeView[],
  motion: boolean,
  activeNodeId: string | null,
  positions: Record<string, Point>,
  signalingBridgeIds?: ReadonlySet<string>,
): MeshFlowEdge[] {
  if (!bridges.length) {
    return [
      { id: "ghost-bridge", source: LOCAL, target: BRIDGE, type: "meshEdge", data: { kind: "ghost", motion: false, bend: 0 } },
      { id: "ghost-join", source: LOCAL, target: JOIN, type: "meshEdge", data: { kind: "ghost", motion: false, bend: 0 } },
    ];
  }

  const localY = (positions[LOCAL]?.y ?? 0) + NODE_SIZES.local.height / 2;
  const hubBend = (hubId: string) => {
    const hubY = (positions[hubId]?.y ?? 0) + NODE_SIZES.bridge.height / 2;
    return hubY > localY ? 0.06 : -0.06;
  };
  const incident = (source: string, target: string) =>
    activeNodeId !== null && (source === activeNodeId || target === activeNodeId);
  const remotes = cards.slice(1);
  const standbyEdges: MeshFlowEdge[] = [];
  const mutedEdges: MeshFlowEdge[] = [];
  const activeEdges: MeshFlowEdge[] = [];

  for (const bridge of bridges) {
    const hubId = bridgeNodeId(bridge.bridgeId);
    const peers = remotes.filter(card => card.hubId === hubId);
    const activity = activityFor(bridge, peers, signalingBridgeIds);
    const forwardingPeers = peers.filter(card => card.kind === "bridge");
    const kind: MeshEdgeKind = activity === "forwarding" ? "bridge-active"
      : activity === "signaling" ? "bridge-signaling"
        : activity === "error" ? "bridge-error"
          : activity === "offline" ? "offline"
            : "bridge-standby";
    const edge: MeshFlowEdge = {
      id: `bridge-uplink:${bridge.bridgeId}`,
      source: LOCAL,
      target: hubId,
      type: "meshEdge",
      data: {
        kind,
        bridgeId: bridge.bridgeId,
        outbound: forwardingPeers.some(card => card.outbound),
        inbound: forwardingPeers.some(card => card.inbound),
        highlighted: incident(LOCAL, hubId),
        motion: motion && bridge.state === "online",
        bend: hubBend(hubId),
      },
    };
    if (kind === "bridge-standby") standbyEdges.push(edge);
    else if (kind === "offline" || kind === "bridge-error") mutedEdges.push(edge);
    else activeEdges.push(edge);
  }

  for (const card of remotes) {
    const kind = card.kind === "local" ? "online" : card.kind;
    const hubId = card.hubId;
    const hubBridgeId = hubId && isBridgeNodeId(hubId) ? hubId.slice("bridge:".length) : undefined;
    const outerBend = hubId ? hubBend(hubId) : -0.06;
    if (kind === "p2p") {
      if (hubId) {
        standbyEdges.push({
          id: `bridge-peer:${hubId}:${card.id}`,
          source: hubId,
          target: card.id,
          type: "meshEdge",
          data: {
            kind: "bridge-standby",
            peerId: card.id,
            bridgeId: hubBridgeId,
            highlighted: incident(hubId, card.id),
            motion: false,
            bend: outerBend,
          },
        });
      }
      activeEdges.push({
        id: `edge:${card.id}`,
        source: LOCAL,
        target: card.id,
        type: "meshEdge",
        data: {
          kind: "p2p",
          peerId: card.id,
          label: card.edgeLabel,
          outbound: card.outbound,
          inbound: card.inbound,
          highlighted: incident(LOCAL, card.id),
          motion,
          bend: outerBend < 0 ? 0.05 : -0.05,
        },
      });
    } else if (kind === "bridge") {
      const source = hubId ?? LOCAL;
      activeEdges.push({
        id: `edge:${card.id}`,
        source,
        target: card.id,
        type: "meshEdge",
        data: {
          kind: "bridge",
          peerId: card.id,
          bridgeId: hubBridgeId,
          label: card.edgeLabel,
          outbound: card.outbound,
          inbound: card.inbound,
          highlighted: incident(source, card.id),
          motion,
          bend: outerBend,
        },
      });
    } else {
      const source = hubId ?? LOCAL;
      mutedEdges.push({
        id: `edge:${card.id}`,
        source,
        target: card.id,
        type: "meshEdge",
        data: {
          kind,
          peerId: card.id,
          bridgeId: hubBridgeId,
          label: card.edgeLabel,
          highlighted: incident(source, card.id),
          motion,
          bend: outerBend,
        },
      });
    }
  }

  // Paint quiet standby affiliation lines beneath active data links.
  return [...standbyEdges, ...mutedEdges, ...activeEdges];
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

function MeshFlowCanvas({ cards, bridges, selected, onSelect, active, signalingBridgeIds }: CanvasProps) {
  const { t } = useTranslation("nodes");
  const { fitView } = useReactFlow();
  const [hovered, setHovered] = useState<string | null>(null);
  const [draggingId, setDraggingId] = useState<string | null>(null);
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
    buildNodes(cards, bridges, selected, motion, onSelect, defaults, t, signalingBridgeIds), []);
  const [nodes, setNodes, onNodesChange] = useNodesState<MeshFlowNode>(initialNodes);
  const previousMode = useRef(modeKey);

  useEffect(() => {
    const modeChanged = previousMode.current !== modeKey;
    previousMode.current = modeKey;
    setNodes(current => {
      const existingById = new Map(current.map(node => [node.id, node]));
      const preserved: Record<string, Point> = modeChanged ? defaults : { ...defaults };
      if (!modeChanged) {
        for (const node of current) preserved[node.id] = node.position;
      }
      const nextNodes = buildNodes(cards, bridges, selected, motion, onSelect, preserved, t, signalingBridgeIds);
      if (modeChanged) return nextNodes;
      // Preserve live React Flow runtime fields (dragging, measured) so selecting on drag start or polling never disturbs an active drag.
      return nextNodes.map(next => {
        const prev = existingById.get(next.id);
        return prev ? ({ ...prev, data: next.data, draggable: next.draggable } as MeshFlowNode) : next;
      });
    });
    if (modeChanged) {
      requestAnimationFrame(() => void fitView({ padding: 0.22, maxZoom: 1, duration: 220 }));
    }
  }, [cards, bridges, selected, motion, onSelect, defaults, t, setNodes, fitView, modeKey, signalingBridgeIds]);

  const activeNodeId = draggingId ?? hovered;
  const edges = useMemo(() => buildEdges(cards, bridges, motion, activeNodeId, defaults, signalingBridgeIds),
    [cards, bridges, motion, activeNodeId, defaults, signalingBridgeIds]);

  const reset = useCallback(() => {
    const fresh = initialPositions(cards, hubs);
    setNodes(buildNodes(cards, bridges, selected, motion, onSelect, fresh, t, signalingBridgeIds));
    requestAnimationFrame(() => void fitView({ padding: 0.22, maxZoom: 1, duration: 220 }));
  }, [cards, bridges, selected, motion, onSelect, t, setNodes, fitView, hubs, signalingBridgeIds]);

  return <>
    <div className="mesh-canvas mesh-canvas-shell" data-slot="mesh-canvas">
      <ReactFlow
        nodes={nodes}
        edges={edges}
        nodeTypes={nodeTypes}
        edgeTypes={edgeTypes}
        onNodesChange={onNodesChange}
        onNodeClick={(_event, node) => onSelect(node.id)}
        onNodeDragStart={(_event, node) => {
          setDraggingId(node.id);
          onSelect(node.id);
        }}
        onNodeDragStop={() => setDraggingId(null)}
        onNodeMouseEnter={(_event, node) => setHovered(node.id)}
        onNodeMouseLeave={() => setHovered(null)}
        fitView
        fitViewOptions={{ padding: 0.22, maxZoom: 1 }}
        minZoom={0.35}
        maxZoom={2.5}
        zoomOnScroll
        panOnDrag
        nodesConnectable={false}
        elementsSelectable={false}
        proOptions={{ hideAttribution: true }}
        aria-label={t("canvas")}
      >
        <Background variant={BackgroundVariant.Dots} gap={26} size={1.1} color="var(--line2)" />
      </ReactFlow>
    </div>
    <MeshFooter onReset={reset} />
  </>;
}

export function MeshCanvas(props: CanvasProps) {
  return <ReactFlowProvider>
    <MeshFlowCanvas {...props} />
  </ReactFlowProvider>;
}
