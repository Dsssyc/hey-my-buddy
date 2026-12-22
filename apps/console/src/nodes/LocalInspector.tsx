import { Copy } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { Button } from "../components/ui/button";
import { Input } from "../components/ui/input";
import { CopyableIdentifier } from "../components/CopyableIdentifier";
import { formatDateTime, formatNumber } from "../i18n/format";
import type { ExecutionNode } from "../types";
import { ConfirmNodeAction, Facts, InlineAlias, InspectorSection, NodeBuddyEntry } from "./InspectorParts";
import type { MeshSharing } from "./use-mesh-sharing";
import type { NodeActions } from "./use-node-actions";
import { stopBinding, type InboundExecution, type NodesLive } from "./types";

export function LocalInspector({ node, live, nodes, enabledCount, actions, sharing, onSetup, active, inviteFocus }: {
  node: ExecutionNode; live: NodesLive; nodes: ExecutionNode[]; enabledCount: number; actions: NodeActions; sharing: MeshSharing;
  onSetup: () => void; active: boolean; inviteFocus?: { seq: number; bridgeId: string | null };
}) {
  const { t } = useTranslation("nodes");
  const [stop, setStop] = useState<{ execution: InboundExecution; trigger: HTMLButtonElement } | null>(null);
  const [unbindPeer, setUnbindPeer] = useState<{ boardId: string; trigger: HTMLButtonElement } | null>(null);
  const [inboundTab, setInboundTab] = useState<"active" | "peers">("active");
  const activeTabRef = useRef<HTMLButtonElement>(null);
  const peersTabRef = useRef<HTMLButtonElement>(null);
  const [inviteBridgeId, setInviteBridgeId] = useState<string | null>(inviteFocus?.bridgeId ?? null);
  const inviteButton = useRef<HTMLButtonElement>(null);
  useEffect(() => {
    if (!inviteFocus?.seq) return;
    if (inviteFocus.bridgeId) setInviteBridgeId(inviteFocus.bridgeId);
    const target = inviteButton.current;
    if (!target) return;
    target.scrollIntoView?.({ block: "nearest" });
    target.focus();
  }, [inviteFocus]);
  const shareableBridges = live.bridges.filter(bridge => bridge.state === "online" && bridge.seedUrl !== null);
  const inviteBridge = shareableBridges.find(bridge => bridge.bridgeId === inviteBridgeId) ?? shareableBridges[0] ?? null;
  const bridged = Boolean(inviteBridge?.bridgeUrl);
  const shareable = inviteBridge !== null;
  const executions = live.inboundExecutions.filter(execution => !execution.stopped || execution.status === "sealing");
  const inbound = new Map(live.inboundPeers.map(peer => [peer.boardId, peer]));
  const nameFor = (boardId: string) => {
    const peer = inbound.get(boardId);
    return nodes.find(remote => remote.peerBoardId === boardId || remote.nodeId === peer?.peerNodeId)?.alias
      ?? peer?.peerNodeName;
  };
  const copyField = (label: string, value: string) => <div className="node-inline-form">
    <Input className="font-mono" type="text" aria-label={label} value={value} readOnly
      onFocus={event => event.currentTarget.select()} />
    <Button type="button" variant="ghost" size="icon-sm" aria-label={t("copyLink", { label })}
      onClick={() => void sharing.copy(value)}><Copy aria-hidden="true" /></Button>
  </div>;
  const switchInboundTab = (next: "active" | "peers") => {
    setInboundTab(next);
    (next === "active" ? activeTabRef : peersTabRef).current?.focus();
  };
  return <>
    <InspectorSection title={t("nodeDetails")}>
      <Facts rows={[
        [t("nodeName"), node.nodeName],
        [t("alias"), <InlineAlias key={node.nodeId} value={node.userAlias} placeholder={node.nodeName}
          disabled={!actions.canWrite}
          onSave={async nodeAlias => Boolean(await actions.run("node_rename", { nodeId: node.nodeId, nodeAlias }, { snapshot: true }))} />],
        [t("id"), <CopyableIdentifier value={node.nodeId} />],
        [t("platform"), <code>{node.platform} / {node.arch}</code>],
      ]} />
      <NodeBuddyEntry nodeId={node.nodeId} enabledCount={enabledCount} />
    </InspectorSection>
    <InspectorSection title={t("share")}>
      {shareable ? <>
        {shareableBridges.length > 1 && <div className="node-actions" role="group" aria-label={t("inviteBridge")}>
          {shareableBridges.map(bridge => {
            const bridgeName = bridge.label || bridge.bridgeUrl?.replace(/^https?:\/\//, "") || t("bridge");
            return <Button key={bridge.bridgeId} size="sm" variant={inviteBridge?.bridgeId === bridge.bridgeId ? "default" : "outline"}
              aria-pressed={inviteBridge?.bridgeId === bridge.bridgeId} disabled={!actions.canWrite}
              onClick={() => setInviteBridgeId(bridge.bridgeId)}>{bridgeName}</Button>;
          })}
        </div>}
        <div className="node-actions">
          <Button ref={inviteButton} size="sm" disabled={!actions.canWrite}
            onClick={() => void sharing.makeTicket(live.bridges.length > 1 ? inviteBridge!.bridgeId : undefined)}>{t("generateTicket")}</Button>
        </div>
        {bridged && <p className="node-note">{t("ticketAutoMesh")}</p>}
        {sharing.ticket && <>
          {copyField(t("pairTicket"), sharing.ticket.link)}
          <div className="node-invite-meta">
            <p className="node-note">{t("singleUse")} · {t("expires", { date: formatDateTime(sharing.ticket.expiresAt * 1000) })}</p>
            <Button type="button" variant="ghost" size="sm" onClick={sharing.clear}>{t("dismissInvite")}</Button>
          </div>
        </>}
        {sharing.feedback && <p className="node-note" role="status">{t(sharing.feedback === "copied" ? "copied" : "copyFailed")}</p>}
      </> : <Button size="sm" variant="outline" className="self-start" onClick={onSetup}>{t("configure")}</Button>}
    </InspectorSection>
    <section className="node-inspector-section">
      <div className="node-tabs" role="tablist" aria-label={t("inboundSection")}
        onKeyDown={event => {
          if (event.key === "ArrowRight" || event.key === "ArrowLeft") {
            event.preventDefault();
            switchInboundTab(inboundTab === "active" ? "peers" : "active");
          }
        }}>
        <button ref={activeTabRef} type="button" role="tab" className="node-tab"
          aria-selected={inboundTab === "active"} tabIndex={inboundTab === "active" ? 0 : -1}
          onClick={() => setInboundTab("active")}>
          <span>{t("inboundExecutions")}</span>{" "}
          <span className="node-tab-count">{formatNumber(executions.length)}</span>
        </button>
        <button ref={peersTabRef} type="button" role="tab" className="node-tab"
          aria-selected={inboundTab === "peers"} tabIndex={inboundTab === "peers" ? 0 : -1}
          onClick={() => setInboundTab("peers")}>
          <span>{t("inboundPeers")}</span>{" "}
          <span className="node-tab-count">{formatNumber(live.inboundPeers.length)}</span>
        </button>
      </div>
      {inboundTab === "active" ? (
        executions.length === 0 ? <p className="node-note">{t("noInboundExecutions")}</p> : <ul className="node-records">
          {executions.map(execution => <li key={JSON.stringify(stopBinding(execution))}>
            <div className="node-record">
              <strong>{nameFor(execution.boardId) ?? execution.sourceNodeName ?? execution.boardId}</strong>
              <span>{execution.displayHarness ?? t("unknown")} / {execution.displayModel ?? t("unknown")}</span>
              <span>{execution.cancelRequested && !execution.stopped ? t("stopRequested")
                : execution.stopped && execution.terminationReason ? t("ownerStopped") : t(`execution.${execution.status}`)}</span>
            </div>
            {!execution.stopped && !execution.cancelRequested &&
              <Button variant="outline" size="sm" className="node-danger" disabled={!actions.canWrite}
                onClick={event => setStop({ execution, trigger: event.currentTarget })}>{t("stopExecution")}</Button>}
          </li>)}
        </ul>
      ) : (
        live.inboundPeers.length === 0 ? <p className="node-note">{t("noInboundPeers")}</p> : <ul className="node-records">
          {live.inboundPeers.map(peer => <li key={peer.boardId}>
            <div className="node-record">
              <strong>{nameFor(peer.boardId) ?? peer.boardId}</strong>
              {peer.pairedAt && <time dateTime={peer.pairedAt}>{formatDateTime(Date.parse(peer.pairedAt))}</time>}
              <span>{t(peer.state === "active" ? "allowed" : "draining")} · {t("activeExecutions", { n: formatNumber(peer.activeCount) })}</span>
            </div>
            {peer.state === "active" && <Button size="sm" variant="outline" className="node-danger" disabled={!actions.canWrite}
              onClick={event => setUnbindPeer({ boardId: peer.boardId, trigger: event.currentTarget })}>{t("unbind")}</Button>}
          </li>)}
        </ul>
      )}
    </section>
    {stop && <ConfirmNodeAction active={active} title={t("stopTitle")} description={t("stopDescription")} label={t("stopExecution")}
      busy={actions.busy} canWrite={actions.canWrite} error={actions.error} trigger={stop.trigger} onCancel={() => setStop(null)}
      onConfirm={async () => {
        if (await actions.run("inbound_stop", stopBinding(stop.execution))) setStop(null);
      }} />}
    {unbindPeer && <ConfirmNodeAction active={active} title={t("unbindInboundTitle")} description={t("unbindInboundDescription")} label={t("unbind")}
      busy={actions.busy} canWrite={actions.canWrite} error={actions.error} trigger={unbindPeer.trigger} onCancel={() => setUnbindPeer(null)}
      onConfirm={async () => {
        if (await actions.run("inbound_revoke", { boardId: unbindPeer.boardId }, { snapshot: true })) setUnbindPeer(null);
      }} />}
  </>;
}
