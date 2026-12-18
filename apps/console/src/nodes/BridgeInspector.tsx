import { useId, useState, type FormEvent } from "react";
import { useTranslation } from "react-i18next";
import { Button } from "../components/ui/button";
import { Input } from "../components/ui/input";
import { formatDateTime } from "../i18n/format";
import { ConfirmNodeAction, DirectionSelect, Facts, InspectorSection, SasCode } from "./InspectorParts";
import { pairReply, type NodesLive, type PairingDirection, type PairingRequest } from "./types";
import type { NodeActions } from "./use-node-actions";

export function OutgoingPairing({ request }: { request: PairingRequest }) {
  const { t } = useTranslation("nodes");
  return <div className="node-outgoing">
    {request.status !== "rejected" && request.status !== "expired" && <SasCode code={request.sas} />}
    <p className="node-note">{t(`pairStatus.${request.status}`)} · {t("expires", { date: formatDateTime(request.expiresAt * 1000) })}</p>
  </div>;
}

export function BridgeInspector({ live, actions, onMeshChange, focusJoin, active }: {
  live: NodesLive; actions: NodeActions; onMeshChange: () => void; focusJoin: boolean; active: boolean;
}) {
  const { t } = useTranslation("nodes");
  const id = useId();
  const [link, setLink] = useState("");
  const [bridge, setBridge] = useState(live.network.bridgeUrl ?? "");
  const [token, setToken] = useState("");
  const [secret, setSecret] = useState("");
  const [direction, setDirection] = useState<PairingDirection>("bidirectional");
  const [disable, setDisable] = useState<HTMLButtonElement | null>(null);
  const [notice, setNotice] = useState<"joined" | "ticketRedeemed" | "configured" | null>(null);
  const [invalidLink, setInvalidLink] = useState(false);
  const invite = link.trim().startsWith("hmb-pair://");
  const requests = live.pairingRequests.filter(request => request.side === "outgoing");

  async function join(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const target = link.trim();
    if (!/^hmb-(mesh|pair):\/\/[\w-]+$/.test(target)) { setInvalidLink(true); return; }
    const result = invite
      ? await actions.run("mesh_pair", { target, bidirectional: direction === "bidirectional" }, { schema: pairReply, snapshot: true })
      : await actions.run("mesh_join", { link: target }, { snapshot: true });
    if (result) {
      onMeshChange();
      setLink("");
      setNotice(invite ? "ticketRedeemed" : "joined");
    }
  }

  async function configure(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const network = { bridge: bridge.trim(), bridgeToken: token.trim(), ...(secret.trim() ? { clusterSecret: secret.trim() } : {}) };
    if (await actions.run("mesh_configure", { network }, { snapshot: true })) {
      onMeshChange();
      setToken(""); setSecret("");
      setNotice("configured");
    }
  }

  return <>
    {live.network.configured && <InspectorSection title={t("connection")}>
      <Facts rows={[
        [t("bridgeUrl"), <code>{live.network.bridgeUrl ?? "—"}</code>],
        [t("relayId"), <code>{live.network.relayId ?? "—"}</code>],
      ]} />
      <div className="node-actions">
        <Button variant="outline" size="sm" disabled={!actions.canWrite || live.network.state !== "online"}
          onClick={() => void actions.run("mesh_discover", {})}>{t("discover")}</Button>
        <Button variant="outline" size="sm" className="node-danger" disabled={!actions.canWrite}
          onClick={event => setDisable(event.currentTarget)}>{t("disable")}</Button>
      </div>
    </InspectorSection>}
    <InspectorSection title={t("join")}>
      <form className="node-form" onSubmit={event => void join(event)}>
        <label htmlFor={`${id}-join`}>{t("joinLink")}</label>
        <Input id={`${id}-join`} value={link} onChange={event => { setLink(event.target.value); setInvalidLink(false); setNotice(null); }}
          className="font-mono" placeholder="hmb-mesh://… / hmb-pair://…" autoComplete="off" spellCheck={false} autoFocus={focusJoin}
          aria-invalid={invalidLink || undefined} aria-describedby={invalidLink ? `${id}-link-error` : undefined} required disabled={!actions.canWrite} />
        {invalidLink && <p id={`${id}-link-error`} role="alert" className="node-note text-fail">{t("invalidLink")}</p>}
        {invite && <DirectionSelect value={direction} onChange={setDirection} disabled={!actions.canWrite} />}
        <Button type="submit" size="sm" className="self-start" disabled={!actions.canWrite || !link.trim()}>
          {t(invite ? "redeemTicket" : "joinMesh")}
        </Button>
        {notice && notice !== "configured" && <p role="status" className="node-note">{t(notice)}</p>}
      </form>
    </InspectorSection>
    <InspectorSection title={t("configure")}>
      <form className="node-form" onSubmit={event => void configure(event)}>
        <label htmlFor={`${id}-url`}>{t("bridgeUrl")}</label>
        <Input id={`${id}-url`} type="url" value={bridge} onChange={event => setBridge(event.target.value)}
          required placeholder="https://bridge.example.net:8443" spellCheck={false} autoComplete="off" disabled={!actions.canWrite} />
        <label htmlFor={`${id}-token`}>{t("token")}</label>
        <Input id={`${id}-token`} type="password" value={token} onChange={event => setToken(event.target.value)}
          required autoComplete="off" disabled={!actions.canWrite} />
        <label htmlFor={`${id}-secret`}>{t("clusterSecret")}</label>
        <Input id={`${id}-secret`} type="password" value={secret} onChange={event => setSecret(event.target.value)}
          autoComplete="off" disabled={!actions.canWrite} />
        <Button type="submit" size="sm" variant="outline" className="self-start" disabled={!actions.canWrite || !bridge.trim() || !token.trim()}>{t("applyBridge")}</Button>
        {notice === "configured" && <p role="status" className="node-note">{t("configured")}</p>}
      </form>
    </InspectorSection>
    {requests.length > 0 && <InspectorSection title={t("outgoingRequests")}>
      <ul className="node-records">
        {requests.map(request => <li key={request.requestId} className="node-request-row">
          <strong>{request.nodeName}</strong>
          <OutgoingPairing request={request} />
        </li>)}
      </ul>
    </InspectorSection>}
    {disable && <ConfirmNodeAction active={active} title={t("disableTitle")} description={t("disableDescription")} label={t("disable")}
      busy={actions.busy} canWrite={actions.canWrite} trigger={disable} onCancel={() => setDisable(null)}
      onConfirm={async () => {
        const result = await actions.run("node_network", { action: "disable" }, { snapshot: true });
        if (result) onMeshChange();
        setDisable(null);
      }} />}
  </>;
}
