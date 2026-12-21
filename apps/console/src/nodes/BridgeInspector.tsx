import { useId, useState, type FormEvent, type ReactNode } from "react";
import { useTranslation } from "react-i18next";
import type { BridgeView } from "../types";
import { CopyableIdentifier } from "../components/CopyableIdentifier";
import { Button } from "../components/ui/button";
import { Collapsible, CollapsibleContent, CollapsibleTrigger, Disclosure } from "../components/ui/collapsible";
import { Input } from "../components/ui/input";
import { ConfirmNodeAction, DirectionSelect, Facts, InspectorSection } from "./InspectorParts";
import { pairReply, type NodesLive, type PairingDirection } from "./types";
import type { NodeActions } from "./use-node-actions";

const PAIR_LINK = /^hmb-pair:\/\/[\w-]+$/;
const BRIDGE_LINK = /^hmb-bridge:\/\/[\w-]+$/;

function BridgeAlias({ bridge, actions }: { bridge: BridgeView; actions: NodeActions }) {
  const { t } = useTranslation("nodes");
  const id = useId();
  const [draft, setDraft] = useState<string | null>(null);
  const value = draft ?? bridge.label ?? "";
  const label = value.trim() || null;
  const current = bridge.label?.trim() || null;
  const placeholder = bridge.bridgeUrl?.replace(/^https?:\/\//, "") || t("bridge");
  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (await actions.run("mesh_configure", { action: "rename", bridgeId: bridge.bridgeId, label })) setDraft(null);
  }
  return <form className="node-inline-form" onSubmit={event => void save(event)}>
    <div>
      <label htmlFor={id}>{t("alias")}</label>
      <Input id={id} value={value} maxLength={64} placeholder={placeholder} disabled={!actions.canWrite}
        onChange={event => setDraft(event.target.value)} />
    </div>
    <Button size="sm" variant="outline" type="submit" disabled={!actions.canWrite || label === current}>{t("saveAlias")}</Button>
  </form>;
}

export function BridgeInspector({ live: _live, bridge, join, actions, onMeshChange, active }: {
  live: NodesLive; bridge: BridgeView | null; join: boolean; actions: NodeActions; onMeshChange: () => void; active: boolean;
}) {
  const { t } = useTranslation("nodes");
  const id = useId();
  const [link, setLink] = useState("");
  const [direction, setDirection] = useState<PairingDirection>("bidirectional");
  const [remove, setRemove] = useState<HTMLButtonElement | null>(null);
  const [notice, setNotice] = useState<"ticketRedeemed" | "configured" | "updated" | null>(null);
  const [invalidLink, setInvalidLink] = useState(false);
  const [addLink, setAddLink] = useState("");
  const [invalidAddLink, setInvalidAddLink] = useState(false);
  const [invalidBridgeLink, setInvalidBridgeLink] = useState(false);
  const [detailsOpen, setDetailsOpen] = useState(false);

  async function pair(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const target = link.trim();
    if (!PAIR_LINK.test(target)) { setInvalidLink(true); return; }
    const result = await actions.run(
      "mesh_pair",
      { target, bidirectional: direction === "bidirectional" },
      { schema: pairReply, snapshot: true, signaling: true },
    );
    if (result) {
      onMeshChange();
      setLink("");
      setNotice("ticketRedeemed");
    }
  }

  async function addByLink(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const target = addLink.trim();
    if (!BRIDGE_LINK.test(target)) { setInvalidAddLink(true); return; }
    if (await actions.run("mesh_configure", { action: "add", bridgeLink: target }, { snapshot: true, signaling: true })) {
      onMeshChange();
      setAddLink("");
      setNotice("configured");
    }
  }

  async function update(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const target = link.trim();
    if (!BRIDGE_LINK.test(target)) { setInvalidBridgeLink(true); return; }
    if (!bridge) return;
    if (await actions.run("mesh_configure", { action: "update", bridgeId: bridge.bridgeId, bridgeLink: target }, { snapshot: true, signaling: true })) {
      onMeshChange();
      setLink("");
      setNotice("updated");
    }
  }

  const joinSection = <InspectorSection title={t("join")}>
    <form className="node-form" onSubmit={event => void pair(event)}>
      <label htmlFor={`${id}-join`}>{t("joinLink")}</label>
      <Input id={`${id}-join`} value={link} onChange={event => { setLink(event.target.value); setInvalidLink(false); setNotice(null); }}
        className="font-mono" placeholder="hmb-pair://…" autoComplete="off" spellCheck={false} autoFocus={join}
        aria-invalid={invalidLink || undefined} aria-describedby={invalidLink ? `${id}-link-error` : undefined} required disabled={!actions.canWrite} />
      {invalidLink && <p id={`${id}-link-error`} role="alert" className="node-note text-fail">{t("invalidLink")}</p>}
      <DirectionSelect value={direction} onChange={setDirection} disabled={!actions.canWrite} />
      <Button type="submit" size="sm" className="self-start" disabled={!actions.canWrite || !link.trim()}>
        {t("redeemTicket")}
      </Button>
      {notice === "ticketRedeemed" && <p role="status" className="node-note">{t("ticketRedeemed")}</p>}
    </form>
  </InspectorSection>;

  const addSection = <InspectorSection title={t("addBridge")}>
    <form className="node-form" onSubmit={event => void addByLink(event)}>
      <label htmlFor={`${id}-add-link`}>{t("bridgeLink")}</label>
      <Input id={`${id}-add-link`} value={addLink} onChange={event => { setAddLink(event.target.value); setInvalidAddLink(false); setNotice(null); }}
        className="font-mono" placeholder="hmb-bridge://…" autoComplete="off" spellCheck={false} autoFocus={!join}
        aria-invalid={invalidAddLink || undefined} aria-describedby={invalidAddLink ? `${id}-add-error` : undefined} required disabled={!actions.canWrite} />
      {invalidAddLink && <p id={`${id}-add-error`} role="alert" className="node-note text-fail">{t("invalidBridgeLink")}</p>}
      <p className="node-note">{t("bridgeLinkNote")}</p>
      <Button type="submit" size="sm" className="self-start" disabled={!actions.canWrite || actions.busy || !addLink.trim()}>
        {t("addByLink")}
      </Button>
      {notice === "configured" && <p role="status" className="node-note">{t("configured")}</p>}
    </form>
  </InspectorSection>;

  if (!bridge) return <>
    {join ? <>{joinSection}{addSection}</> : <>{addSection}{joinSection}</>}
  </>;

  const connectionSection = <InspectorSection title={t("connection")}>
    <Facts rows={[
      [t("bridgeUrl"), <code>{bridge.bridgeUrl ?? "—"}</code>],
      ...(bridge.lastError ? [[t("error"), <code key="lastError">{bridge.lastError}</code>] as [string, ReactNode]] : []),
    ]} />
    <BridgeAlias bridge={bridge} actions={actions} />
    <Collapsible open={detailsOpen} onOpenChange={setDetailsOpen}>
      <CollapsibleTrigger className="group -ml-2.5 inline-flex h-7 items-center gap-2 rounded-md px-2.5 text-xs text-ink2">
        <Disclosure open={detailsOpen} />{t("technicalDetails")}
      </CollapsibleTrigger>
      <CollapsibleContent className="pt-2">
        <Facts rows={[
          [t("bridgeId"), <CopyableIdentifier value={bridge.bridgeId} />],
          [t("relayId"), <code>{bridge.relayId ?? "—"}</code>],
        ]} />
      </CollapsibleContent>
    </Collapsible>
    <div className="node-actions">
      <Button variant="outline" size="sm" className="node-danger" disabled={!actions.canWrite}
        onClick={event => setRemove(event.currentTarget)}>{t("remove")}</Button>
    </div>
  </InspectorSection>;

  const updateSection = <InspectorSection title={t("updateBridge")}>
    <form className="node-form" onSubmit={event => void update(event)}>
      <label htmlFor={`${id}-update-link`}>{t("bridgeLink")}</label>
      <Input id={`${id}-update-link`} value={link} onChange={event => { setLink(event.target.value); setInvalidBridgeLink(false); setNotice(null); }}
        className="font-mono" placeholder="hmb-bridge://…" autoComplete="off" spellCheck={false}
        aria-invalid={invalidBridgeLink || undefined} aria-describedby={invalidBridgeLink ? `${id}-update-error` : undefined} required disabled={!actions.canWrite} />
      {invalidBridgeLink && <p id={`${id}-update-error`} role="alert" className="node-note text-fail">{t("invalidBridgeLink")}</p>}
      <Button type="submit" size="sm" variant="outline" className="self-start" disabled={!actions.canWrite || actions.busy || !link.trim()}>
        {t("updateBridgeAction")}
      </Button>
      {notice === "updated" && <p role="status" className="node-note">{t("updated")}</p>}
    </form>
  </InspectorSection>;

  return <>
    {connectionSection}
    {updateSection}
    {remove && <ConfirmNodeAction active={active} title={t("removeTitle")} description={t("removeDescription")} label={t("remove")}
      busy={actions.busy} canWrite={actions.canWrite} error={actions.error} trigger={remove} onCancel={() => setRemove(null)}
      onConfirm={async () => {
        if (await actions.run("mesh_configure", { action: "remove", bridgeId: bridge.bridgeId }, { snapshot: true })) {
          onMeshChange();
          setRemove(null);
        }
      }} />}
  </>;
}
