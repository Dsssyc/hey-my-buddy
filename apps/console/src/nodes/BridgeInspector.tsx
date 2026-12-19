import { useId, useState, type FormEvent, type ReactNode } from "react";
import { useTranslation } from "react-i18next";
import type { BridgeView } from "../types";
import { Button } from "../components/ui/button";
import { Input } from "../components/ui/input";
import { ConfirmNodeAction, DirectionSelect, Facts, InspectorSection } from "./InspectorParts";
import { pairReply, type NodesLive, type PairingDirection } from "./types";
import type { NodeActions } from "./use-node-actions";

const PAIR_LINK = /^hmb-pair:\/\/[\w-]+$/;
const BRIDGE_LINK = /^hmb-bridge:\/\/[\w-]+$/;

export function BridgeInspector({ live, bridge, join, actions, onMeshChange, active }: {
  live: NodesLive; bridge: BridgeView | null; join: boolean; actions: NodeActions; onMeshChange: () => void; active: boolean;
}) {
  const { t } = useTranslation("nodes");
  const id = useId();
  const [link, setLink] = useState("");
  const [bridgeUrl, setBridgeUrl] = useState("");
  const [token, setToken] = useState("");
  const [secret, setSecret] = useState("");
  const [label, setLabel] = useState("");
  const [direction, setDirection] = useState<PairingDirection>("bidirectional");
  const [remove, setRemove] = useState<HTMLButtonElement | null>(null);
  const [notice, setNotice] = useState<"ticketRedeemed" | "configured" | "updated" | null>(null);
  const [invalidLink, setInvalidLink] = useState(false);
  const [addLink, setAddLink] = useState("");
  const [invalidAddLink, setInvalidAddLink] = useState(false);
  const [invalidBridgeLink, setInvalidBridgeLink] = useState(false);

  async function pair(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const target = link.trim();
    if (!PAIR_LINK.test(target)) { setInvalidLink(true); return; }
    const result = await actions.run(
      "mesh_pair",
      { target, bidirectional: direction === "bidirectional" },
      { schema: pairReply, snapshot: true },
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
    if (await actions.run("mesh_configure", { action: "add", bridgeLink: target }, { snapshot: true })) {
      onMeshChange();
      setAddLink("");
      setNotice("configured");
    }
  }

  async function configure(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const network = {
      bridge: bridgeUrl.trim(), bridgeToken: token.trim(),
      ...(secret.trim() ? { clusterSecret: secret.trim() } : {}),
      ...(label.trim() ? { label: label.trim() } : {}),
    };
    if (await actions.run("mesh_configure", { action: "add", network }, { snapshot: true })) {
      onMeshChange();
      setBridgeUrl(""); setToken(""); setSecret(""); setLabel("");
      setNotice("configured");
    }
  }

  async function update(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const target = link.trim();
    if (!BRIDGE_LINK.test(target)) { setInvalidBridgeLink(true); return; }
    if (!bridge) return;
    if (await actions.run("mesh_configure", { action: "update", bridgeId: bridge.bridgeId, bridgeLink: target }, { snapshot: true })) {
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
        className="font-mono" placeholder="hmb-bridge://…" autoComplete="off" spellCheck={false}
        aria-invalid={invalidAddLink || undefined} aria-describedby={invalidAddLink ? `${id}-add-error` : undefined} required disabled={!actions.canWrite} />
      {invalidAddLink && <p id={`${id}-add-error`} role="alert" className="node-note text-fail">{t("invalidBridgeLink")}</p>}
      <Button type="submit" size="sm" variant="outline" className="self-start" disabled={!actions.canWrite || actions.busy || !addLink.trim()}>
        {t("addByLink")}
      </Button>
      {notice === "configured" && <p role="status" className="node-note">{t("configured")}</p>}
    </form>
    <p className="node-note">{t("manualBridge")}</p>
    <form className="node-form" onSubmit={event => void configure(event)}>
      <label htmlFor={`${id}-url`}>{t("bridgeUrl")}</label>
      <Input id={`${id}-url`} type="url" value={bridgeUrl} onChange={event => setBridgeUrl(event.target.value)}
        required placeholder="https://bridge.example.net:8443" spellCheck={false} autoComplete="off" disabled={!actions.canWrite} />
      <label htmlFor={`${id}-token`}>{t("token")}</label>
      <Input id={`${id}-token`} type="password" value={token} onChange={event => setToken(event.target.value)}
        required autoComplete="off" disabled={!actions.canWrite} />
      <label htmlFor={`${id}-secret`}>{t("clusterSecret")}</label>
      <Input id={`${id}-secret`} type="password" value={secret} onChange={event => setSecret(event.target.value)}
        autoComplete="off" disabled={!actions.canWrite} />
      <label htmlFor={`${id}-label`}>{t("bridgeLabel")}</label>
      <Input id={`${id}-label`} value={label} onChange={event => setLabel(event.target.value)}
        autoComplete="off" disabled={!actions.canWrite} />
      <Button type="submit" size="sm" variant="outline" className="self-start" disabled={!actions.canWrite || actions.busy || !bridgeUrl.trim() || !token.trim()}>{t("applyBridge")}</Button>
    </form>
  </InspectorSection>;

  if (!bridge) return <>
    {join ? <>{joinSection}{addSection}</> : <>{addSection}{joinSection}</>}
  </>;

  const host = bridge.bridgeUrl?.replace(/^https?:\/\//, "") ?? null;
  const connectionSection = <InspectorSection title={t("connection")}>
    <Facts rows={[
      [t("bridge"), bridge.label || host || t("bridge")],
      [t("bridgeUrl"), <code>{bridge.bridgeUrl ?? "—"}</code>],
      [t("relayId"), <code>{bridge.relayId ?? "—"}</code>],
      [t("bridgeLabel"), bridge.label ?? "—"],
      ...(bridge.lastError ? [[t("error"), <code key="lastError">{bridge.lastError}</code>] as [string, ReactNode]] : []),
    ]} />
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
