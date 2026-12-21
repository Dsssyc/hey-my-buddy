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
import { linkKind } from "./topology";

export type Inspection =
  | { kind: "local"; node: ExecutionNode }
  | { kind: "bridge"; bridgeId: string | null; join: boolean }
  | { kind: "paired"; node: ExecutionNode };

export function NodeInspector({ subject, live, nodes, actions, sharing, active, onSetup, inviteFocus }: {
  subject: Inspection; live: NodesLive; nodes: ExecutionNode[]; actions: NodeActions; sharing: MeshSharing;
  active: boolean; onSetup: () => void; inviteFocus?: { seq: number; bridgeId: string | null };
}) {
  const { t } = useTranslation("nodes");
  const [revoke, setRevoke] = useState<{ nodeId: string; trigger: HTMLButtonElement } | null>(null);
  const { kind } = subject;
  const bridge = kind === "bridge" && subject.bridgeId !== null
    ? live.bridges.find(item => item.bridgeId === subject.bridgeId) ?? null : null;
  const link = kind === "paired" ? linkKind(subject.node, live) : "offline";
  const status = kind === "paired" ? link
    : kind === "bridge" ? (bridge ? (bridge.state === "error" ? "error" : bridge.state === "online" ? "bridge" : "offline") : "ghost")
      : kind;
  const title = kind === "paired" ? subject.node.alias : kind === "local" ? subject.node.alias
    : bridge ? (bridge.label || bridge.bridgeUrl?.replace(/^https?:\/\//, "") || t("bridge"))
      : subject.join ? t("join") : live.bridges.length ? t("addBridge") : t("setup");
  const headStatus = kind === "paired" ? t(`link.${link}`)
    : kind === "bridge" ? (bridge ? t(bridge.state) : t("unconfigured")) : t(kind);
  const bridgeKey = kind === "bridge" ? subject.bridgeId ?? (subject.join ? "join" : "add") : null;
  const activeRevoke = kind === "paired" && revoke?.nodeId === subject.node.nodeId ? revoke : null;
  return <aside className="node-inspector" tabIndex={-1} aria-label={t("inspector")} data-slot="node-inspector">
    <header className="node-inspector-heading">
      <div className="node-inspector-eyebrow">
        <p>{t(`inspectorKind.${kind}`)}</p>
        {kind === "paired" && <Button size="sm" variant="outline" className="node-danger node-header-action"
          disabled={!actions.canWrite}
          onClick={event => setRevoke({ nodeId: subject.node.nodeId, trigger: event.currentTarget })}>{t("revokeTrust")}</Button>}
      </div>
      <div className="node-inspector-title"><h2>{title}</h2><span data-mesh-kind={status} className="node-status"><i />{headStatus}</span></div>
    </header>
    {actions.error != null && <p className="node-command-error" role="alert">{errorText(actions.error)}</p>}
    <div className="node-inspector-body" tabIndex={0}>
      {kind === "local" && <LocalInspector node={subject.node} live={live} nodes={nodes} actions={actions} sharing={sharing} onSetup={onSetup} active={active} inviteFocus={inviteFocus} />}
      {kind === "bridge" && <BridgeInspector key={bridgeKey} bridge={bridge} join={subject.join} live={live} actions={actions} onMeshChange={sharing.clear} active={active} />}
      {kind === "paired" && <PairedInspector key={subject.node.nodeId} node={subject.node} live={live} actions={actions} active={active} />}
    </div>
    {activeRevoke && <ConfirmNodeAction active={active} title={t("revokeTitle")} description={t("revokeDescription")} label={t("revokeTrust")}
      busy={actions.busy} canWrite={actions.canWrite} error={actions.error} trigger={activeRevoke.trigger} onCancel={() => setRevoke(null)}
      onConfirm={async () => {
        if (await actions.run("node_revoke", { nodeId: activeRevoke.nodeId }, { snapshot: true })) setRevoke(null);
      }} />}
  </aside>;
}
