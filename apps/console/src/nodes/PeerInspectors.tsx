import { useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import type { z } from "zod";
import { errorText } from "../api";
import { CopyableIdentifier } from "../components/CopyableIdentifier";
import { Button } from "../components/ui/button";
import { Checkbox } from "../components/ui/checkbox";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "../components/ui/dialog";
import { locale } from "../i18n";
import { byteText } from "../settings/storage-display";
import type { ExecutionNode } from "../types";
import { Facts, InlineAlias, InspectorSection, NodeBuddyEntry } from "./InspectorParts";
import { accountScopePreview, type NodesLive } from "./types";
import { bridgeFor, collaborationDirection, isAuthRevoked, linkKind, peerFor } from "./topology";
import type { NodeActions } from "./use-node-actions";

export function formatRtt(ms: number) {
  return `${new Intl.NumberFormat(locale, { maximumFractionDigits: 1 }).format(ms)} ms`;
}

function bytes(value: number | null | undefined) {
  return value == null ? "—" : byteText(value);
}

export function PairedInspector({ node, live, enabledCount, actions, active }: {
  node: ExecutionNode; live: NodesLive; enabledCount: number; actions: NodeActions; active: boolean;
}) {
  const { t } = useTranslation("nodes");
  const scopeControl = useRef<HTMLButtonElement>(null);
  const [scopePreview, setScopePreview] = useState<z.infer<typeof accountScopePreview> | null>(null);
  const kind = linkKind(node, live);
  const path = peerFor(node, live.bridges)?.selectedPath;
  const telemetry = kind !== "offline" ? path : null;
  const owner = bridgeFor(node, live.bridges);
  const bridgeName = owner ? owner.label || owner.bridgeUrl?.replace(/^https?:\/\//, "") || t("bridge") : null;

  async function scope(next: "shared" | "separate") {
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

  const revoked = isAuthRevoked(node, live);
  const direction = collaborationDirection(node, live);

  return <>
    <InspectorSection title={t("nodeDetails")}>
      {revoked && <p className="node-note text-fail node-auth-warning" role="status">{t("authRevokedNote")}</p>}
      <Facts rows={[
        [t("nodeName"), node.nodeName],
        [t("alias"), <InlineAlias key={node.nodeId} value={node.userAlias} placeholder={node.nodeName}
          disabled={!actions.canWrite}
          onSave={async nodeAlias => Boolean(await actions.run("node_rename", { nodeId: node.nodeId, nodeAlias }, { snapshot: true }))} />],
        [t("id"), <CopyableIdentifier value={node.nodeId} />],
        [t("platform"), <code>{node.platform} / {node.arch}</code>],
        [t("bridge"), <code>{bridgeName ?? "—"}</code>],
        [t("direction"), revoked ? t(`peerDirectionRevoked.${direction}`) : t(`peerDirection.${direction}`)],
      ]} />
      <dl className="node-metrics" data-slot="node-metrics">
        <div>
          <dt>{t("rtt")}</dt>
          <dd>{telemetry?.rttMs != null ? formatRtt(telemetry.rttMs) : "—"}</dd>
        </div>
        <div>
          <dt>{t("sent")}</dt>
          <dd>{bytes(telemetry?.sentBytes)}</dd>
        </div>
        <div>
          <dt>{t("received")}</dt>
          <dd>{bytes(telemetry?.receivedBytes)}</dd>
        </div>
      </dl>
      <NodeBuddyEntry nodeId={node.nodeId} enabledCount={enabledCount} />
    </InspectorSection>
    <InspectorSection title={t("concurrencyScope")}>
      <label className="node-checkbox">
        <Checkbox
          ref={scopeControl}
          checked={node.accountScope === "shared"}
          disabled={!actions.canWrite}
          onCheckedChange={checked => void scope(checked === true ? "shared" : "separate")}
        />
        <span>{t("joinSharedConcurrency")}</span>
      </label>
      <p className="node-note">{t(node.accountScope === "shared" ? "sharedConcurrencyNote" : "separateConcurrencyNote")}</p>
    </InspectorSection>
    {scopePreview && <Dialog open={active} onOpenChange={open => { if (!open && !actions.busy) setScopePreview(null); }}>
      <DialogContent className="max-h-[calc(100dvh-2rem)] overflow-y-auto" onCloseAutoFocus={event => {
        event.preventDefault();
        scopeControl.current?.focus();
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
  </>;
}
