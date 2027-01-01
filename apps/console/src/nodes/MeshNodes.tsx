import { Handle, Position, type Node, type NodeProps } from "@xyflow/react";
import { Globe, Laptop, LayoutGrid, Plus, Server } from "lucide-react";
import { memo, type KeyboardEvent } from "react";
import type { Card } from "./layout";

export type BridgeActivity = "forwarding" | "signaling" | "standby" | "offline" | "error";

export type CardNodeData = {
  targetId: string;
  card: Card;
  label: string;
  selected: boolean;
  motion: boolean;
  onSelect: (id: string) => void;
};

export type BridgeNodeData = {
  targetId: string;
  title: string;
  subtitle: string;
  configured: boolean;
  online: boolean;
  activity: BridgeActivity;
  motion: boolean;
  label: string;
  selected: boolean;
  bridgeId: string | null;
  onSelect: (id: string) => void;
};

export type GhostNodeData = {
  targetId: string;
  title: string;
  subtitle: string;
  label: string;
  selected: boolean;
  onSelect: (id: string) => void;
};

export type MeshCardNodeType = Node<CardNodeData, "meshCard">;
export type MeshBridgeNodeType = Node<BridgeNodeData, "meshBridge">;
export type MeshGhostNodeType = Node<GhostNodeData, "meshGhost">;
export type MeshFlowNode = MeshCardNodeType | MeshBridgeNodeType | MeshGhostNodeType;

function PlatformIcon({ platform = "" }: { platform?: string }) {
  const os = platform.toLowerCase();
  const Icon = os.includes("win") && os !== "darwin" ? LayoutGrid : os === "darwin" || os.startsWith("mac") ? Laptop : Server;
  return <Icon size={17} strokeWidth={1.65} aria-hidden="true" className="mesh-node-icon" />;
}

function handleKey(event: KeyboardEvent<HTMLDivElement>, onSelect: () => void) {
  if (event.key === "Enter" || event.key === " ") {
    event.preventDefault();
    onSelect();
  }
}

function CenterHandles() {
  return <>
    <Handle type="source" position={Position.Right} className="mesh-hidden-handle" isConnectable={false} />
    <Handle type="target" position={Position.Left} className="mesh-hidden-handle" isConnectable={false} />
  </>;
}

export const MeshCardNode = memo(function MeshCardNode({ data }: NodeProps<MeshCardNodeType>) {
  const { card, selected, motion, label, targetId, onSelect } = data;
  const busy = Boolean(card.inbound || card.outbound);
  return <div
    role="button"
    tabIndex={0}
    aria-label={card.warning ? `${card.title} · ${card.warning}` : label}
    aria-pressed={selected}
    data-mesh-target={targetId}
    data-mesh-kind={card.warning ? "auth-revoked" : card.kind}
    data-mesh-frame
    data-selected={selected}
    className="mesh-card-node"
    onKeyDown={event => handleKey(event, () => onSelect(targetId))}
  >
    <CenterHandles />
    <span className="mesh-card-accent" aria-hidden="true" />
    <div className="mesh-node-content">
      <div className="mesh-node-identity">
        <PlatformIcon platform={card.platform} />
        <div className="mesh-node-name">
          <div><strong>{card.title}</strong><span>{card.tag}</span></div>
          <p>{card.subtitle}</p>
        </div>
      </div>
      {card.detail && <div className="mesh-node-detail">
        {busy && <i className={motion ? "mesh-breathe" : undefined} aria-hidden="true" />}
        <span className={card.warning ? "text-fail" : undefined}>{card.warning ?? card.detail}</span>
        {card.enabled && <small>{card.enabled}</small>}
      </div>}
    </div>
  </div>;
});

const hubShape = "-84,-22 -72,-34 72,-34 84,-22 84,22 72,34 -72,34 -84,22";
const hubHalo = "-90,-25 -75,-40 75,-40 90,-25 90,25 75,40 -75,40 -90,25";

export const MeshBridgeNode = memo(function MeshBridgeNode({ data }: NodeProps<MeshBridgeNodeType>) {
  const { targetId, title, subtitle, configured, online, activity, motion, label, selected, bridgeId, onSelect } = data;
  const kind = !configured ? "ghost" : activity === "error" ? "error" : online ? "bridge" : "offline";
  const pulsing = motion && (activity === "signaling" || activity === "forwarding");
  return <div
    role="button"
    tabIndex={0}
    aria-label={label}
    aria-pressed={selected}
    data-mesh-target={targetId}
    data-mesh-kind={kind}
    data-bridge-activity={configured ? activity : "unconfigured"}
    data-bridge-id={bridgeId ?? undefined}
    data-mesh-frame
    data-selected={selected}
    className="mesh-bridge-node"
    onKeyDown={event => handleKey(event, () => onSelect(targetId))}
  >
    <CenterHandles />
    <svg className="mesh-hub-svg" viewBox="-94 -44 188 88" aria-hidden="true">
      {configured && <polygon className={pulsing ? "mesh-hub-halo mesh-hub-halo-active" : "mesh-hub-halo"} points={hubHalo} />}
      <polygon className="mesh-hub-frame" points={hubShape} />
    </svg>
    <div className="mesh-hub-inner">
      <Globe size={17} strokeWidth={1.6} aria-hidden="true" className="mesh-hub-icon" />
      <div className="mesh-hub-copy">
        <strong>{title}</strong>
        <span>{subtitle}</span>
      </div>
    </div>
  </div>;
});

export const MeshGhostNode = memo(function MeshGhostNode({ data }: NodeProps<MeshGhostNodeType>) {
  const { targetId, title, subtitle, label, selected, onSelect } = data;
  return <div
    role="button"
    tabIndex={0}
    aria-label={label}
    aria-pressed={selected}
    data-mesh-target={targetId}
    data-mesh-kind="ghost"
    data-mesh-frame
    data-selected={selected}
    className="mesh-ghost-node"
    onKeyDown={event => handleKey(event, () => onSelect(targetId))}
  >
    <CenterHandles />
    <div className="mesh-ghost-inner">
      <Plus size={15} strokeWidth={1.75} aria-hidden="true" />
      <div className="mesh-ghost-copy">
        <strong>{title}</strong>
        <span>{subtitle}</span>
      </div>
    </div>
  </div>;
});

export const nodeTypes = {
  meshCard: MeshCardNode,
  meshBridge: MeshBridgeNode,
  meshGhost: MeshGhostNode,
};
