import { useState } from "react";
import { useTranslation } from "react-i18next";
import type { ExecutionNode } from "../types";
import { errorText } from "../api";
import { Button } from "../components/ui/button";
import { BridgeInspector } from "./BridgeInspector";
import { ConfirmNodeAction } from "./InspectorParts";
import { LocalInspector } from "./LocalInspector";
import { PairedInspector } from "./PeerInspectors";
import type { NodesLive } from "./types";
import type { MeshSharing } from "./use-mesh-sharing";
import type { NodeActions } from "./use-node-actions";
import { isAuthRevoked, linkKind, peerFor } from "./topology";

export type Inspection =
  | { kind: "local"; node: ExecutionNode }
  | { kind: "bridge"; bridgeId: string | null; join: boolean }
  | { kind: "paired"; node: ExecutionNode };

export function NodeInspector({ subject, live, nodes, enabledByNode, actions, sharing, active, onSetup, pairingFocus }: {
  subject: Inspection; live: NodesLive; nodes: ExecutionNode[]; enabledByNode: ReadonlyMap<string, number>;
  actions: NodeActions; sharing: MeshSharing; active: boolean; onSetup: () => void;
  pairingFocus: { seq: number; bridgeId: string | null };
}) {
  const { t } = useTranslation("nodes");
  const [revoke, setRevoke] = useState<{ nodeId: string; trigger: HTMLButtonElement } | null>(null);
  const [removeBridge, setRemoveBridge] = useState<{ bridgeId: string; trigger: HTMLButtonElement } | null>(null);
  const { kind } = subject;
  const bridge = kind === "bridge" && subject.bridgeId !== null
    ? live.bridges.find(item => item.bridgeId === subject.bridgeId) ?? null : null;
  const link = kind === "paired" ? linkKind(subject.node, live) : "offline";
  const transportKind = kind === "paired" && link !== "offline"
    ? peerFor(subject.node, live.bridges)?.selectedPath?.kind ?? null : null;
  const authRevoked = kind === "paired" && isAuthRevoked(subject.node, live);
  const status = kind === "paired" ? (authRevoked ? "auth-revoked" : link)
    : kind === "bridge" ? (bridge ? (bridge.state === "error" ? "error" : bridge.state === "online" ? "bridge" : "offline") : "ghost")
      : kind;
  const title = kind === "paired" ? subject.node.alias : kind === "local" ? subject.node.alias
    : bridge ? (bridge.label || bridge.bridgeUrl?.replace(/^https?:\/\//, "") || t("bridge"))
      : subject.join ? t("join") : live.bridges.length ? t("addBridge") : t("configure");
  const eyebrowStatus = kind === "local" ? t("local")
    : kind === "paired" ? (authRevoked ? t("authRevoked") : transportKind ? `${t(`link.${link}`)} · ${transportKind}` : t(`link.${link}`))
      : bridge ? `${t("bridge")} · ${t(bridge.state)}`
        : subject.join ? t("meshLabel")
          : live.bridges.length ? t("bridge") : `${t("bridge")} · ${t("unconfigured")}`;
  const bridgeKey = kind === "bridge" ? subject.bridgeId ?? (subject.join ? "join" : "add") : null;
  const activeRevoke = kind === "paired" && revoke?.nodeId === subject.node.nodeId ? revoke : null;
  const activeRemoveBridge = kind === "bridge" && bridge && removeBridge?.bridgeId === bridge.bridgeId ? removeBridge : null;
  return <aside className="node-inspector" tabIndex={-1} aria-label={t("inspector")} data-slot="node-inspector">
    <header className="node-inspector-heading">
      <h2>{title}</h2>
      <div className="node-inspector-meta">
        <span data-mesh-kind={status} className="node-status-pill"><i aria-hidden="true" />{eyebrowStatus}</span>
        {kind === "paired" && <Button size="sm" variant="outline" className="node-danger node-header-action"
          disabled={!actions.canWrite}
          onClick={event => setRevoke({ nodeId: subject.node.nodeId, trigger: event.currentTarget })}>{t("unbind")}</Button>}
        {kind === "bridge" && bridge && <Button size="sm" variant="outline" className="node-danger node-header-action"
          disabled={!actions.canWrite}
          onClick={event => setRemoveBridge({ bridgeId: bridge.bridgeId, trigger: event.currentTarget })}>{t("removeShort")}</Button>}
      </div>
    </header>
    {actions.error != null && <p className="node-command-error" role="alert">{errorText(actions.error)}</p>}
    <div className="node-inspector-body" tabIndex={0}>
      {kind === "local" && <LocalInspector node={subject.node} live={live} nodes={nodes}
        enabledCount={enabledByNode.get(subject.node.nodeId) ?? 0}
        actions={actions} sharing={sharing} onSetup={onSetup} active={active} pairingFocus={pairingFocus} />}
      {kind === "bridge" && <BridgeInspector key={bridgeKey} bridge={bridge} join={subject.join} actions={actions} />}
      {kind === "paired" && <PairedInspector key={subject.node.nodeId} node={subject.node} live={live}
        enabledCount={enabledByNode.get(subject.node.nodeId) ?? 0} actions={actions} active={active} />}
    </div>
    {activeRevoke && <ConfirmNodeAction active={active} title={t("unbindNodeTitle")} description={t("unbindNodeDescription")} label={t("unbind")}
      busy={actions.busy} canWrite={actions.canWrite} error={actions.error} trigger={activeRevoke.trigger} onCancel={() => setRevoke(null)}
      onConfirm={async () => {
        if (await actions.run("node_revoke", { nodeId: activeRevoke.nodeId }, { snapshot: true })) setRevoke(null);
      }} />}
    {activeRemoveBridge && <ConfirmNodeAction active={active} title={t("removeTitle")} description={t("removeDescription")} label={t("remove")}
      busy={actions.busy} canWrite={actions.canWrite} error={actions.error} trigger={activeRemoveBridge.trigger} onCancel={() => setRemoveBridge(null)}
      onConfirm={async () => {
        if (await actions.run("mesh_configure", { action: "remove", bridgeId: activeRemoveBridge.bridgeId }, { snapshot: true })) setRemoveBridge(null);
      }} />}
  </aside>;
}
