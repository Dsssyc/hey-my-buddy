import { useMemo, useState } from "react";
import { Plus } from "lucide-react";
import { useTranslation, type UseTranslationResponse } from "react-i18next";
import { errorText, type ConsoleApi } from "../api";
import { Button } from "../components/ui/button";
import { formatNumber } from "../i18n/format";
import { useDocumentVisible } from "../page-visibility";
import type { ExecutionNode, Snapshot } from "../types";
import { BRIDGE, JOIN, LOCAL, type Card } from "./layout";
import { MeshCanvas } from "./MeshCanvas";
import { NodeInspector, type Inspection } from "./NodeInspector";
import { formatRtt } from "./PeerInspectors";
import { linkKind, peerFor, sasDigits } from "./topology";
import type { NodesLive } from "./types";
import { useNodeActions, usePairingCompletion } from "./use-node-actions";
import { useMeshSharing } from "./use-mesh-sharing";
import "./nodes.css";

type Translate = UseTranslationResponse<"nodes", undefined>["t"];
type Tile = { card: Card; subject: Inspection };
const noRequests: NodesLive["pairingRequests"] = [];

function meshTiles(snapshot: Snapshot, live: NodesLive, t: Translate): Tile[] {
  const local = snapshot.executionNodes.find(node => node.isLocal)!;
  const enabled = new Map<string, number>();
  for (const buddy of snapshot.buddies) {
    if (buddy.enabled) enabled.set(buddy.nodeId, (enabled.get(buddy.nodeId) ?? 0) + 1);
  }
  const platform = (node: Pick<ExecutionNode, "platform" | "arch">) => `${node.platform} / ${node.arch}`;
  const enabledTag = (id: string) => t("enabled", { n: formatNumber(enabled.get(id) ?? 0) });
  const inbound = live.inboundExecutions.filter(execution => execution.status === "running" && !execution.stopped);
  const localOutbound = Object.entries(live.activeExecutionsByNode)
    .reduce((total, [nodeId, count]) => nodeId === local.nodeId ? total : total + count, 0);
  const tiles: Tile[] = [{
    subject: { kind: "local", node: local },
    card: { id: LOCAL, kind: "local", title: local.alias, platform: local.platform, subtitle: platform(local), tag: t("local"),
      detail: t("localActivity", { inbound: formatNumber(inbound.length), outbound: formatNumber(localOutbound) }),
      enabled: enabledTag(local.nodeId), inbound: inbound.length > 0, outbound: localOutbound > 0 },
  }];
  if (!live.network.configured) return tiles;

  const paired = snapshot.executionNodes.filter(node => !node.isLocal && node.trustState === "active");
  const pairedIds = new Set(paired.map(node => node.nodeId));
  const pending = live.pairingRequests.filter(request => request.side === "incoming");
  const pendingIds = new Set(pending.map(request => request.nodeId));
  for (const node of paired) {
    const kind = linkKind(node, live);
    const outbound = live.activeExecutionsByNode[node.nodeId] ?? 0;
    const boardId = node.peerBoardId ?? live.inboundPeers.find(peer => peer.peerNodeId === node.nodeId)?.boardId;
    const fromPeer = inbound.filter(execution => execution.boardId === boardId).length;
    const rtt = peerFor(node, live)?.selectedPath?.rttMs;
    const transport = kind === "p2p" ? "P2P" : kind === "bridge" ? "Bridge" : undefined;
    tiles.push({ subject: { kind: "paired", node }, card: {
      id: `node:${node.nodeId}`, kind, title: node.alias, platform: node.platform, subtitle: platform(node),
      tag: kind === "offline" ? t("offline") : t(node.accountScope),
      detail: outbound + fromPeer > 0 ? t("activeExecutions", { n: formatNumber(outbound + fromPeer) })
        : t(kind === "offline" ? "offline" : "idle"),
      enabled: enabledTag(node.nodeId), outbound: outbound > 0, inbound: fromPeer > 0,
      edgeLabel: transport && (rtt == null ? transport : `${formatRtt(rtt)} · ${transport}`),
    } });
  }

  for (const request of pending) {
    tiles.push({ subject: { kind: "pending", request }, card: {
      id: `request:${request.requestId}`, kind: "pending", title: request.nodeName, tag: t("pending"),
      subtitle: t(request.direction), detail: `SAS ${sasDigits(request.sas)}`, edgeLabel: `SAS ${sasDigits(request.sas)}`,
    } });
  }
  for (const peer of live.discoveredPeers) {
    if (pairedIds.has(peer.nodeId) || pendingIds.has(peer.nodeId)) continue;
    tiles.push({ subject: { kind: "discovered", peer }, card: {
      id: `node:${peer.nodeId}`, kind: "discovered", title: peer.nodeName, platform: peer.platform,
      subtitle: platform(peer), tag: t("discovered"),
    } });
  }
  return tiles;
}

type NodesViewProps = {
  api: ConsoleApi; snapshot: Snapshot; active: boolean; writable: boolean; live: NodesLive | null; readError: unknown;
  refreshLive: () => Promise<void>; refreshSnapshot: () => Promise<unknown>; onExpired: () => void;
};

export function NodesView({ api, snapshot, active, writable, live, readError, refreshLive, refreshSnapshot, onExpired }: NodesViewProps) {
  const { t } = useTranslation("nodes");
  const visible = useDocumentVisible();
  const [selection, select] = useState(LOCAL);
  const commands = { api, csrf: snapshot.csrfToken, writable, refreshLive, refreshSnapshot, onExpired };
  const actions = useNodeActions(commands);
  const sharing = useMeshSharing(actions);
  const pairing = usePairingCompletion(commands, visible, live?.pairingRequests ?? noRequests);
  const tiles = useMemo(() => live ? meshTiles(snapshot, live, t) : [], [live, snapshot, t]);
  const cards = useMemo(() => tiles.map(tile => tile.card), [tiles]);
  if (!live) return <div className="nodes-loading">
    {readError != null ? <><p role="alert">{errorText(readError)}</p><Button variant="outline" size="sm" onClick={() => void refreshLive()}>{t("retry")}</Button></>
      : <p role="status">{t("loading")}</p>}
  </div>;

  const { network } = live;
  const local = tiles[0];
  const selected = selection === BRIDGE || selection === JOIN ? selection : tiles.some(tile => tile.card.id === selection) ? selection
    : network.configured ? BRIDGE : LOCAL;
  const subject: Inspection = selected === BRIDGE || selected === JOIN ? { kind: "bridge", join: selected === JOIN }
    : tiles.find(tile => tile.card.id === selected)?.subject ?? local.subject;
  const tally = (kinds: string[]) => formatNumber(cards.filter(card => kinds.includes(card.kind)).length);
  const bridged = Boolean(network.bridgeUrl);
  const shareable = network.state === "online" && network.seedUrl !== null;
  // bridgeUrl is already an origin with credentials and path stripped by the read surface.
  const bridgeHost = network.bridgeUrl?.replace(/^https?:\/\//, "") ?? null;

  return <div className="nodes-workspace" data-slot="nodes-workspace">
    <div className="mesh-stage" data-slot="mesh-stage">
      <header className="mesh-hud">
        <div className="mesh-summary">
          <div className="mesh-summary-line">
            <i data-online={network.state === "online"} aria-hidden="true" />
            <h2>{t(network.configured ? "mesh" : "singleNode")}</h2>
            {network.configured && <p>{t("meshCounts", { paired: tally(["p2p", "bridge", "online", "offline"]), direct: tally(["p2p"]),
              relayed: tally(["bridge"]), offline: tally(["offline"]), discovered: tally(["discovered"]) })}</p>}
          </div>
          {network.configured ? <ul className="mesh-legend" aria-label={t("legend")}>
              {(["p2p", "bridge", "pending", "offline"] as const).map(kind =>
                <li key={kind} data-mesh-kind={kind}><i aria-hidden="true" />{t(`link.${kind}`)}</li>)}
            </ul> : <p>{t("singleNodeHint")}</p>}
        </div>
        <div className="node-actions mesh-hud-actions">
          <Button variant="outline" size="sm" onClick={() => select(JOIN)}><Plus aria-hidden="true" />{t("join")}</Button>
          {network.configured ? <>
            {bridged && shareable && <Button variant="outline" size="sm" disabled={!actions.canWrite}
              onClick={() => { select(LOCAL); void sharing.copyLink(); }}>{t("copyMesh")}</Button>}
            {shareable && <Button size="sm" disabled={!actions.canWrite}
              onClick={() => { select(LOCAL); void sharing.makeTicket(bridged); }}>{t("generateTicket")}</Button>}
          </> : <Button size="sm" onClick={() => select(BRIDGE)}>{t("configure")}</Button>}
        </div>
      </header>
      {readError != null && <div className="mesh-read-notice" role="alert">
        <span>{errorText(readError)}</span><Button size="sm" variant="outline" onClick={() => void refreshLive()}>{t("retry")}</Button>
      </div>}
      {pairing && <p className="mesh-read-notice" role={pairing.error ? "alert" : "status"}>
        {pairing.error ? t("completionFailed", { name: pairing.name, error: errorText(pairing.error) }) : t("pairedWith", { name: pairing.name })}
      </p>}
      <MeshCanvas key={String(network.configured)} cards={cards} configured={network.configured} bridgeHost={bridgeHost}
        bridgeOnline={network.state === "online"} selected={selected} onSelect={select} active={active && visible} />
    </div>
    <NodeInspector subject={subject} live={live} nodes={snapshot.executionNodes} actions={actions} sharing={sharing} active={active}
      onSetup={() => select(BRIDGE)} />
  </div>;
}
