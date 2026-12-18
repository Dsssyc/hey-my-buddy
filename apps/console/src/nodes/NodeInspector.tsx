import { useTranslation } from "react-i18next";
import type { ExecutionNode } from "../types";
import { errorText } from "../api";
import { BridgeInspector } from "./BridgeInspector";
import { LocalInspector } from "./LocalInspector";
import { DiscoveredInspector, IncomingInspector, PairedInspector } from "./PeerInspectors";
import type { DiscoveredPeer, NodesLive, PairingRequest } from "./types";
import type { MeshSharing } from "./use-mesh-sharing";
import type { NodeActions } from "./use-node-actions";
import { linkKind } from "./topology";

export type Inspection =
  | { kind: "local"; node: ExecutionNode }
  | { kind: "bridge"; join: boolean }
  | { kind: "paired"; node: ExecutionNode }
  | { kind: "discovered"; peer: DiscoveredPeer }
  | { kind: "pending"; request: Extract<PairingRequest, { side: "incoming" }> };

export function NodeInspector({ subject, live, nodes, actions, sharing, active, onSetup }: {
  subject: Inspection; live: NodesLive; nodes: ExecutionNode[]; actions: NodeActions; sharing: MeshSharing;
  active: boolean; onSetup: () => void;
}) {
  const { t } = useTranslation("nodes");
  const { kind } = subject;
  const status = kind === "paired" ? linkKind(subject.node, live)
    : kind === "bridge" ? live.network.state === "online" ? "bridge" : "offline" : kind;
  const title = kind === "bridge" ? t(live.network.configured ? "bridge" : "setup")
    : kind === "pending" ? subject.request.nodeName : kind === "discovered" ? subject.peer.nodeName : subject.node.alias;
  const headStatus = kind === "paired" ? t(`link.${linkKind(subject.node, live)}`)
    : kind === "bridge" ? t(live.network.configured ? live.network.state : "unconfigured") : t(kind);
  return <aside className="node-inspector" tabIndex={-1} aria-label={t("inspector")} data-slot="node-inspector">
    <header className="node-inspector-heading">
      <p>{t(`inspectorKind.${kind}`)}</p>
      <div><h2>{title}</h2><span data-mesh-kind={status} className="node-status"><i />{headStatus}</span></div>
    </header>
    {actions.error != null && <p className="node-command-error" role="alert">{errorText(actions.error)}</p>}
    <div className="node-inspector-body" tabIndex={0}>
      {kind === "local" && <LocalInspector node={subject.node} live={live} nodes={nodes} actions={actions} sharing={sharing} onSetup={onSetup} active={active} />}
      {kind === "bridge" && <BridgeInspector key={String(subject.join)} live={live} actions={actions} onMeshChange={sharing.clear} focusJoin={subject.join} active={active} />}
      {kind === "paired" && <PairedInspector key={subject.node.nodeId} node={subject.node} live={live} actions={actions} active={active} />}
      {kind === "discovered" && <DiscoveredInspector key={subject.peer.nodeId} peer={subject.peer} requests={live.pairingRequests} actions={actions} />}
      {kind === "pending" && <IncomingInspector request={subject.request} actions={actions} />}
    </div>
  </aside>;
}
