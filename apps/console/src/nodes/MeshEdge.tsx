import { BaseEdge, EdgeLabelRenderer, useInternalNode, type Edge, type EdgeProps, type InternalNode } from "@xyflow/react";
import { memo } from "react";
import { BRIDGE, JOIN, LOCAL, NODE_SIZES, isBridgeNodeId } from "./layout";
import type { LinkKind } from "./topology";

export type MeshEdgeKind =
  | LinkKind
  | "bridge-active"
  | "bridge-signaling"
  | "bridge-standby"
  | "bridge-error"
  | "ghost";

export type MeshEdgeData = {
  kind: MeshEdgeKind;
  peerId?: string;
  bridgeId?: string;
  label?: string;
  outbound?: boolean;
  inbound?: boolean;
  highlighted?: boolean;
  motion: boolean;
  bend?: number;
};

export type MeshFlowEdge = Edge<MeshEdgeData, "meshEdge">;

function fallbackSize(id: string) {
  if (id === LOCAL) return NODE_SIZES.local;
  if (id === BRIDGE || isBridgeNodeId(id)) return NODE_SIZES.bridge;
  if (id === JOIN) return NODE_SIZES.join;
  return NODE_SIZES.remote;
}

function centerOf(node: InternalNode | undefined, id: string, fallbackX: number, fallbackY: number) {
  if (!node) return { x: fallbackX, y: fallbackY };
  const size = fallbackSize(id);
  const width = node.measured.width || size.width;
  const height = node.measured.height || size.height;
  return {
    x: node.internals.positionAbsolute.x + width / 2,
    y: node.internals.positionAbsolute.y + height / 2,
  };
}

function toneFor(kind: MeshEdgeKind): string {
  if (kind === "bridge-active" || kind === "bridge-signaling" || kind === "bridge" || kind === "online") return "bridge";
  if (kind === "bridge-standby") return "standby";
  if (kind === "bridge-error") return "error";
  return kind;
}

export const MeshEdge = memo(function MeshEdge({
  id, source, target, sourceX, sourceY, targetX, targetY, data,
}: EdgeProps<MeshFlowEdge>) {
  const sourceNode = useInternalNode(source);
  const targetNode = useInternalNode(target);
  const start = centerOf(sourceNode, source, sourceX, sourceY);
  const end = centerOf(targetNode, target, targetX, targetY);
  const kind = data?.kind ?? "online";
  const bend = data?.bend ?? (kind === "p2p" ? 0.06 : kind === "ghost" ? 0 : -0.06);
  const dx = end.x - start.x;
  const dy = end.y - start.y;
  const cx = (start.x + end.x) / 2 - dy * bend;
  const cy = (start.y + end.y) / 2 + dx * bend;
  const path = `M ${start.x} ${start.y} Q ${cx} ${cy} ${end.x} ${end.y}`;
  const labelX = 0.25 * start.x + 0.5 * cx + 0.25 * end.x;
  const labelY = 0.25 * start.y + 0.5 * cy + 0.25 * end.y;
  const activeFlow = Boolean(
    data?.motion
    && (kind === "p2p" || kind === "bridge" || kind === "bridge-active")
    && (data?.outbound || data?.inbound),
  );
  const signalingFlow = Boolean(data?.motion && (kind === "bridge-signaling" || kind === "online"));
  const toneKind = toneFor(kind);
  const highlighted = Boolean(data?.highlighted);

  return <>
    <g
      data-mesh-kind={toneKind}
      data-highlighted={highlighted || undefined}
      className="mesh-edge-group"
    >
      {kind === "p2p" && <path className="mesh-link-glow" d={path} />}
      <BaseEdge
        id={id}
        path={path}
        className={signalingFlow ? "mesh-link mesh-link-signaling" : "mesh-link"}
        data-link={kind}
        data-peer={data?.peerId}
        data-edge-bridge={data?.bridgeId}
        data-highlighted={highlighted || undefined}
      />
      {activeFlow && data?.outbound && <path className="mesh-flow-pulse mesh-flow-outbound" d={path} />}
      {activeFlow && data?.inbound && <path className="mesh-flow-pulse mesh-flow-inbound" d={path} />}
    </g>
    {data?.label && <EdgeLabelRenderer>
      <div
        data-mesh-pill
        data-mesh-kind={toneKind}
        className="mesh-edge-pill nodrag nopan"
        style={{ transform: `translate(-50%, -50%) translate(${labelX}px, ${labelY}px)` }}
      >
        <i aria-hidden="true" />
        <span>{data.label}</span>
      </div>
    </EdgeLabelRenderer>}
  </>;
});

export const edgeTypes = { meshEdge: MeshEdge };
