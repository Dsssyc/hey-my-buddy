import { Copy, Link2 } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { Button } from "../components/ui/button";
import { Input } from "../components/ui/input";
import { CopyableIdentifier } from "../components/CopyableIdentifier";
import { formatDateTime, formatNumber } from "../i18n/format";
import type { ExecutionNode } from "../types";
import { BridgePicker, ConfirmNodeAction, DirectionToggle, Facts, InlineAlias, InspectorSection, NodeBuddyEntry } from "./InspectorParts";
import { formatPairingCountdown, type MeshSharing } from "./use-mesh-sharing";
import type { NodeActions } from "./use-node-actions";
import { stopBinding, type InboundExecution, type NodesLive, type PairingDirection } from "./types";
import { WorkspaceRootDialog } from "./WorkspaceRootDialog";

export function LocalInspector({ node, live, nodes, enabledCount, actions, sharing, onSetup, active, pairingFocus }: {
  node: ExecutionNode; live: NodesLive; nodes: ExecutionNode[]; enabledCount: number; actions: NodeActions; sharing: MeshSharing;
  onSetup: () => void; active: boolean; pairingFocus: { seq: number; bridgeId: string | null };
}) {
  const { t } = useTranslation("nodes");
  const [stop, setStop] = useState<{ execution: InboundExecution; trigger: HTMLButtonElement } | null>(null);
  const [revokeInbound, setRevokeInbound] = useState<{ boardId: string; trigger: HTMLButtonElement } | null>(null);
  const [inboundTab, setInboundTab] = useState<"active" | "peers">("active");
  const activeTabRef = useRef<HTMLButtonElement>(null);
  const peersTabRef = useRef<HTMLButtonElement>(null);
  const [bridgeId, setBridgeId] = useState(pairingFocus.bridgeId);
  const [direction, setDirection] = useState<PairingDirection>("one-way");
  const linkSection = useRef<HTMLDivElement>(null);
  const bridge = live.bridges.find(item => item.bridgeId === bridgeId)
    ?? live.bridges.find(item => item.state === "online" && item.seedUrl !== null) ?? live.bridges[0];
  const shareable = bridge && bridge.state === "online" && bridge.seedUrl !== null;
  const current = sharing.activeFor(bridge?.bridgeId);
  const pairingLink = current?.link;
  useEffect(() => {
    if (!pairingFocus.seq) return;
    if (pairingFocus.bridgeId) setBridgeId(pairingFocus.bridgeId);
    linkSection.current?.scrollIntoView?.({ block: "nearest" });
    const button = linkSection.current?.querySelector<HTMLButtonElement>("button[data-pairing-action]:enabled");
    (button ?? linkSection.current)?.focus();
  }, [pairingFocus]);
  const executions = live.inboundExecutions.filter(execution => !execution.stopped || execution.status === "sealing");
  const inbound = new Map(live.inboundPeers.map(peer => [peer.boardId, peer]));
  const nameFor = (boardId: string) => {
    const peer = inbound.get(boardId);
    return nodes.find(remote => remote.peerBoardId === boardId || remote.nodeId === peer?.peerNodeId)?.alias
      ?? peer?.peerNodeName;
  };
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
        [t("workspaceRoot.label"), live.workspaceRoot
          ? <WorkspaceRootDialog root={live.workspaceRoot} platform={node.platform} actions={actions} active={active} />
          : <span className="text-ink3">{t("workspaceRoot.unavailable")}</span>],
      ]} />
      <NodeBuddyEntry nodeId={node.nodeId} enabledCount={enabledCount} />
    </InspectorSection>
    <InspectorSection title={t("linkDevice")}>
      <div ref={linkSection} className="node-pairing" tabIndex={-1}>
        <BridgePicker bridges={live.bridges} value={bridge?.bridgeId} onChange={setBridgeId} active={active} />
        {shareable ? <>
          <DirectionToggle value={direction} onChange={setDirection} disabled={!actions.canWrite} />
          <Button data-pairing-action size="default" className="w-full" disabled={!actions.canWrite}
            onClick={() => void sharing.generate(bridge.bridgeId, direction)}>
            <Link2 className="size-3.5" aria-hidden="true" />
            <span>{t("generateLink")}</span>
          </Button>
          <p className="node-pairing-hint text-hand">{t(bridge.bridgeUrl ? "bridgedLinkLifetime" : "linkLifetime")}</p>
        </> : <Button data-pairing-action size="sm" variant="outline" className="self-start" onClick={onSetup}>{t("configure")}</Button>}
        {current && <div className="node-pairing-active">
          {pairingLink ? <div className="node-inline-form">
            <Input className="font-mono" type="text" aria-label={t("pairingLink")} value={pairingLink} readOnly
              onFocus={event => event.currentTarget.select()} />
            <Button type="button" variant="ghost" size="icon-sm" aria-label={t("copyLink")}
              onClick={() => void sharing.copy(pairingLink)}><Copy aria-hidden="true" /></Button>
          </div> : <p className="node-note">{t("linkActiveElsewhere")}</p>}
          <div className="node-pairing-meta">
            <span>{t(`dispatchDirection.${current.direction}`)}</span>
            <span role="timer" aria-label={t("linkTimeRemaining")} className="tabular-nums">{formatPairingCountdown(current.seconds)}</span>
            <Button type="button" variant="ghost" size="sm" disabled={!actions.canWrite}
              onClick={() => void sharing.revoke(current.inviteId)}>{t("closeLink")}</Button>
          </div>
          {current.feedback && <p className="node-note" role="status">{t(`copyStatus.${current.feedback}`)}</p>}
        </div>}
      </div>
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
              onClick={event => setRevokeInbound({ boardId: peer.boardId, trigger: event.currentTarget })}>{t("revokeInbound")}</Button>}
          </li>)}
        </ul>
      )}
    </section>
    {stop && <ConfirmNodeAction active={active} title={t("stopTitle")} description={t("stopDescription")} label={t("stopExecution")}
      busy={actions.busy} canWrite={actions.canWrite} error={actions.error} trigger={stop.trigger} onCancel={() => setStop(null)}
      onConfirm={async () => {
        if (await actions.run("inbound_stop", stopBinding(stop.execution))) setStop(null);
      }} />}
    {revokeInbound && <ConfirmNodeAction active={active} title={t("revokeInboundTitle")} description={t("revokeInboundDescription")} label={t("revokeInbound")}
      busy={actions.busy} canWrite={actions.canWrite} error={actions.error} trigger={revokeInbound.trigger} onCancel={() => setRevokeInbound(null)}
      onConfirm={async () => {
        if (await actions.run("inbound_revoke", { boardId: revokeInbound.boardId }, { snapshot: true })) setRevokeInbound(null);
      }} />}
  </>;
}
