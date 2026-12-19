import { useMemo, useState } from "react";
import { Globe, Plus, Ticket } from "lucide-react";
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
import { linkKind, peerFor } from "./topology";
import type { NodesLive } from "./types";
import { useNodeActions } from "./use-node-actions";
import { useMeshSharing } from "./use-mesh-sharing";
import "./nodes.css";

type Translate = UseTranslationResponse<"nodes", undefined>["t"];
type Tile = { card: Card; subject: Inspection };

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
    card: {
      id: LOCAL, kind: "local", title: local.alias, platform: local.platform, subtitle: platform(local), tag: t("local"),
      detail: t("localActivity", { inbound: formatNumber(inbound.length), outbound: formatNumber(localOutbound) }),
      enabled: enabledTag(local.nodeId), inbound: inbound.length > 0, outbound: localOutbound > 0,
    },
  }];
  if (!live.network.configured) return tiles;

  const paired = snapshot.executionNodes.filter(node => !node.isLocal && node.trustState === "active");
  for (const node of paired) {
    const kind = linkKind(node, live);
    const outbound = live.activeExecutionsByNode[node.nodeId] ?? 0;
    const boardId = node.peerBoardId ?? live.inboundPeers.find(peer => peer.peerNodeId === node.nodeId)?.boardId;
    const fromPeer = inbound.filter(execution => execution.boardId === boardId).length;
    const rtt = peerFor(node, live)?.selectedPath?.rttMs;
    const transport = kind === "p2p" ? "P2P" : kind === "bridge" ? "Bridge" : undefined;
    tiles.push({
      subject: { kind: "paired", node },
      card: {
        id: `node:${node.nodeId}`, kind, title: node.alias, platform: node.platform, subtitle: platform(node),
        tag: kind === "offline" ? t("offline") : t(node.accountScope),
        detail: outbound + fromPeer > 0 ? t("activeExecutions", { n: formatNumber(outbound + fromPeer) })
          : t(kind === "offline" ? "offline" : "idle"),
        enabled: enabledTag(node.nodeId), outbound: outbound > 0, inbound: fromPeer > 0,
        edgeLabel: transport && (rtt == null ? transport : `${formatRtt(rtt)} · ${transport}`),
      },
    });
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
            {network.configured && <p>{t("meshCounts", {
              paired: tally(["p2p", "bridge", "online", "offline"]),
              direct: tally(["p2p"]),
              bridged: tally(["bridge"]),
              offline: tally(["offline"]),
            })}</p>}
          </div>
          {network.configured ? <ul className="mesh-legend" aria-label={t("legend")}>
              {(["p2p", "bridge", "offline"] as const).map(kind =>
                <li key={kind} data-mesh-kind={kind}><i aria-hidden="true" />{t(`link.${kind}`)}</li>)}
            </ul> : <p>{t("singleNodeHint")}</p>}
        </div>
        <div className="node-actions mesh-hud-actions">
          <Button variant={network.configured ? "outline" : "default"} size="sm" onClick={() => select(BRIDGE)}>
            <Globe aria-hidden="true" />{t("configure")}
          </Button>
          <Button variant="outline" size="sm" onClick={() => select(JOIN)}><Plus aria-hidden="true" />{t("join")}</Button>
          {network.configured && shareable && <Button size="sm" disabled={!actions.canWrite}
            onClick={() => { select(LOCAL); void sharing.makeTicket(); }}><Ticket aria-hidden="true" />{t("inviteDevice")}</Button>}
        </div>
      </header>
      {readError != null && <div className="mesh-read-notice" role="alert">
        <span>{errorText(readError)}</span><Button size="sm" variant="outline" onClick={() => void refreshLive()}>{t("retry")}</Button>
      </div>}
      <MeshCanvas cards={cards} configured={network.configured} bridgeHost={bridgeHost}
        bridgeOnline={network.state === "online"} selected={selected} onSelect={select} active={active && visible} />
    </div>
    <NodeInspector subject={subject} live={live} nodes={snapshot.executionNodes} actions={actions} sharing={sharing} active={active}
      onSetup={() => select(BRIDGE)} />
  </div>;
}
