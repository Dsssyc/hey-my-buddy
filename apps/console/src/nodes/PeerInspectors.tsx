import { ArrowUpRight } from "lucide-react";
import { useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import type { z } from "zod";
import { errorText } from "../api";
import { buddyHash } from "../buddies/navigation";
import { CopyableIdentifier } from "../components/CopyableIdentifier";
import { Button } from "../components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "../components/ui/dialog";
import { Segmented, SegmentedItem } from "../components/ui/segmented";
import { locale } from "../i18n";
import { formatDateTime, formatNumber } from "../i18n/format";
import type { ExecutionNode } from "../types";
import { OutgoingPairing } from "./BridgeInspector";
import { ConfirmNodeAction, DirectionSelect, Facts, InspectorSection, SasCode } from "./InspectorParts";
import { NodeAlias } from "./LocalInspector";
import { accountScopePreview, pairReply, type DiscoveredPeer, type NodesLive, type PairingDirection, type PairingRequest } from "./types";
import { linkKind, peerFor } from "./topology";
import { waitingForPairing, type NodeActions } from "./use-node-actions";

export function formatRtt(ms: number) {
  return `${new Intl.NumberFormat(locale, { maximumFractionDigits: 1 }).format(ms)} ms`;
}

function bytes(value: number | null | undefined) {
  return value == null ? "—" : `${formatNumber(value)} B`;
}

export function PairedInspector({ node, live, actions, active }: {
  node: ExecutionNode; live: NodesLive; actions: NodeActions; active: boolean;
}) {
  const { t } = useTranslation("nodes");
  const scopeControl = useRef<HTMLDivElement>(null);
  const [scopePreview, setScopePreview] = useState<z.infer<typeof accountScopePreview> | null>(null);
  const [revoke, setRevoke] = useState<HTMLButtonElement | null>(null);
  const kind = linkKind(node, live);
  const path = peerFor(node, live)?.selectedPath;
  const telemetry = kind !== "offline" ? path : null;

  async function scope(next: string) {
    if (next === node.accountScope) return;
    if (next === "separate") {
      const result = await actions.run("node_account_scope", { nodeId: node.nodeId, accountScope: "separate", preview: true },
        { schema: accountScopePreview, read: true });
      if (result) setScopePreview(result.value);
    } else {
      await actions.run("node_account_scope", { nodeId: node.nodeId, accountScope: "shared" }, { snapshot: true });
    }
  }

  async function apply(splitExisting: boolean) {
    if (await actions.run("node_account_scope", {
      nodeId: node.nodeId, accountScope: "separate", splitExisting,
    }, { snapshot: true })) setScopePreview(null);
  }

  return <>
    <InspectorSection title={t("telemetry")}>
      <Facts rows={[
        [t("nodeName"), node.nodeName], [t("nodeId"), <CopyableIdentifier value={node.nodeId} />],
        [t("platform"), <code>{node.platform} / {node.arch}</code>],
        [t("transport"), <span data-mesh-kind={kind}>{t(`link.${kind}`)}{telemetry?.kind ? ` · ${telemetry.kind}` : ""}</span>],
        [t("rtt"), <code>{telemetry?.rttMs != null ? formatRtt(telemetry.rttMs) : "—"}</code>],
        [t("sent"), <code>{bytes(telemetry?.sentBytes)}</code>], [t("received"), <code>{bytes(telemetry?.receivedBytes)}</code>],
      ]} />
      <Button asChild size="sm" variant="outline" className="self-start">
        <a href={buddyHash({ view: "models", nodeId: node.nodeId })}>{t("manageBuddies")}<ArrowUpRight aria-hidden="true" /></a>
      </Button>
    </InspectorSection>
    <InspectorSection title={t("accountScope")}>
      <Segmented ref={scopeControl} value={node.accountScope} onValueChange={next => void scope(next)}
        disabled={!actions.canWrite} className="node-segments" aria-label={t("accountScope")}>
        <SegmentedItem value="shared">{t("shared")}</SegmentedItem>
        <SegmentedItem value="separate">{t("separate")}</SegmentedItem>
      </Segmented>
      <p className="node-note">{t(node.accountScope === "shared" ? "sharedDescription" : "separateDescription")}</p>
    </InspectorSection>
    <InspectorSection title={t("alias")}>
      <NodeAlias node={node} actions={actions} quietLabel />
    </InspectorSection>
    <InspectorSection title={t("trust")}>
      <Button size="sm" variant="outline" className="node-danger self-start" disabled={!actions.canWrite}
        onClick={event => setRevoke(event.currentTarget)}>{t("revokeTrust")}</Button>
    </InspectorSection>
    {scopePreview && <Dialog open={active} onOpenChange={open => { if (!open && !actions.busy) setScopePreview(null); }}>
      <DialogContent className="max-h-[calc(100dvh-2rem)] overflow-y-auto" onCloseAutoFocus={event => {
        event.preventDefault();
        scopeControl.current?.querySelector<HTMLElement>('[aria-checked="true"]')?.focus();
      }}>
        <DialogHeader><DialogTitle>{t("splitTitle")}</DialogTitle>
          <DialogDescription>{t("splitDescription")}</DialogDescription></DialogHeader>
        {scopePreview.affectedMembers.length > 0 ? <ul className="divide-y border-y" aria-label={t("affectedServices")}>
          {scopePreview.affectedMembers.map(member => <li className="grid gap-0.5 py-2 text-sm wrap-anywhere"
            key={JSON.stringify([member.harness, member.provider, member.model])}>
            <strong className="font-medium">{member.model}</strong>
            <span className="text-xs text-ink2">{member.harness} / {member.provider}</span>
            <span className="text-xs text-ink3">{member.currentGroupName} · {t("currentLimit", { limit: member.currentLimit ?? t("defaultLimit") })}</span>
          </li>)}
        </ul> : <p className="node-note">{t("noAffectedServices")}</p>}
        {actions.error != null && <p role="alert" className="text-sm text-fail">{errorText(actions.error)}</p>}
        <DialogFooter>
          <Button variant="ghost" disabled={actions.busy} onClick={() => setScopePreview(null)}>{t("cancel")}</Button>
          <Button variant="outline" disabled={!actions.canWrite} onClick={() => void apply(false)}>{t("keepGroups")}</Button>
          {scopePreview.affectedMembers.length > 0 &&
            <Button disabled={!actions.canWrite} onClick={() => void apply(true)}>{t("splitGroups")}</Button>}
        </DialogFooter>
      </DialogContent>
    </Dialog>}
    {revoke && <ConfirmNodeAction active={active} title={t("revokeTitle")} description={t("revokeDescription")} label={t("revokeTrust")}
      busy={actions.busy} canWrite={actions.canWrite} error={actions.error} trigger={revoke} onCancel={() => setRevoke(null)}
      onConfirm={async () => { if (await actions.run("node_revoke", { nodeId: node.nodeId }, { snapshot: true })) setRevoke(null); }} />}
  </>;
}

export function DiscoveredInspector({ peer, requests, actions }: {
  peer: DiscoveredPeer; requests: PairingRequest[]; actions: NodeActions;
}) {
  const { t } = useTranslation("nodes");
  const [direction, setDirection] = useState<PairingDirection>("bidirectional");
  const request = requests.filter(item => item.side === "outgoing" && item.nodeId === peer.nodeId)
    .sort((left, right) => right.expiresAt - left.expiresAt)[0];
  return <>
    <InspectorSection title={t("previewIdentity")}>
      <Facts rows={[
        [t("nodeId"), <CopyableIdentifier value={peer.nodeId} />],
        [t("platform"), <code>{peer.platform} / {peer.arch}</code>],
        [t("contract"), <code>{peer.contractVersion}</code>],
        [t("relayId"), <code>{peer.relayRoute}</code>],
      ]} />
    </InspectorSection>
    <InspectorSection title={t("pairing")}>
      {request && <OutgoingPairing request={request} />}
      {(!request || !waitingForPairing(request)) && <>
        <DirectionSelect value={direction} onChange={setDirection} disabled={!actions.canWrite} />
        <Button size="sm" className="self-start" disabled={!actions.canWrite} onClick={() => void actions.run("mesh_pair",
          { target: peer.pairRoute, bidirectional: direction === "bidirectional" }, { schema: pairReply })}>{t("startPairing")}</Button>
      </>}
    </InspectorSection>
  </>;
}

export function IncomingInspector({ request, actions }: {
  request: Extract<PairingRequest, { side: "incoming" }>; actions: NodeActions;
}) {
  const { t } = useTranslation("nodes");
  return <InspectorSection title={t("pairing")}>
    <SasCode code={request.sas} />
    <Facts rows={[
      [t("requester"), request.nodeName], [t("nodeId"), <CopyableIdentifier value={request.nodeId} />],
      [t("direction"), t(request.direction)], [t("expiry"), formatDateTime(request.expiresAt * 1000)],
    ]} />
    <div className="node-actions">
      <Button size="sm" disabled={!actions.canWrite}
        onClick={() => void actions.run("mesh_approve", { requestId: request.requestId })}>{t("approve")}</Button>
      <Button size="sm" variant="outline" className="node-danger" disabled={!actions.canWrite}
        onClick={() => void actions.run("mesh_reject", { requestId: request.requestId })}>{t("reject")}</Button>
    </div>
  </InspectorSection>;
}
