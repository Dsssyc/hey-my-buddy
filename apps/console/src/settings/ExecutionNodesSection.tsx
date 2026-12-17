import i18n from "i18next";
import { useId, useRef, useState } from "react";
import { Trans, useTranslation } from "react-i18next";
import { z } from "zod";
import { ApiError, errorText, type ConsoleApi } from "../api";
import { Hint } from "../components/hint";
import { CopyableIdentifier } from "../components/CopyableIdentifier";
import { Button } from "../components/ui/button";
import { Input } from "../components/ui/input";
import { StateMark } from "../components/ui/state-mark";
import { useCopyState } from "../i18n/use-copy-state";
import type { ExecutionNode, NodeNetwork } from "../types";
import { NodeActionDialog, type NodeAction, type NodeCommand } from "./NodeActionDialog";
import { Section } from "./Section";

const liveT = i18n.getFixedT(null, "settings");
const stopReply = z.object({ accepted: z.boolean(), stopped: z.boolean() });

type Controls = {
  api: ConsoleApi;
  csrfToken: string;
  refresh: () => Promise<unknown>;
  unavailable: boolean;
};

function NodeRow({ node, api, csrfToken, refresh, unavailable, onAction }: Controls & {
  node: ExecutionNode; onAction: (action: NodeAction, trigger: HTMLButtonElement) => void;
}) {
  const { t } = useTranslation("settings");
  const inputId = useId();
  const [draft, setDraft] = useState<string>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useCopyState();
  const currentAlias = node.userAlias ?? "";
  const inputValue = draft ?? currentAlias;
  const trimmed = inputValue.trim();
  const nextAlias = trimmed || null;
  const unchanged = nextAlias === node.userAlias;
  const disabled = unavailable || busy || unchanged;
  const refusal = unavailable ? t("nodes.disconnected") : busy ? undefined
    : unchanged ? t(node.userAlias === null ? "nodes.usingDeclaredName" : "nodes.unchanged") : undefined;

  async function submitRename(target: string | null) {
    if (unavailable || busy || target === node.userAlias) return;
    setBusy(true);
    setError("");
    try {
      await api.command("node_rename", { nodeId: node.nodeId, nodeAlias: target }, csrfToken);
      await refresh();
      setDraft(undefined);
    } catch (failure) {
      if (failure instanceof ApiError && failure.code === "ALIAS_CONFLICT") {
        setError(() => liveT("nodes.aliasConflict"));
      } else if (failure instanceof ApiError && failure.code === "INVALID_ARGUMENT") {
        setError(() => liveT("nodes.invalidAlias"));
      } else if (failure instanceof ApiError && failure.code === "NOT_FOUND") {
        setError(() => liveT("nodes.notFound"));
      } else {
        setError(() => errorText(failure));
      }
    } finally {
      setBusy(false);
    }
  }

  const trusted = node.trustState === "active";
  return <li aria-label={node.alias} data-slot="execution-node" className="min-w-0 border-b py-3.5 last:border-b-0 last:pb-0">
    <div className="mb-2 flex flex-wrap items-baseline gap-x-3 gap-y-1">
      <span className="text-sm font-semibold text-foreground wrap-anywhere">{node.alias}</span>
      <span data-slot="node-declared-name" className="text-xs text-ink3 wrap-anywhere">
        {t("nodes.declaredName")} <span className="font-mono text-ink2">{node.nodeName}</span>
      </span>
    </div>
    <div className="mb-2.5 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-ink2">
      <span className={node.isLocal ? undefined : "text-live"}>{t(node.isLocal ? "nodes.local" : "nodes.remote")}</span>
      <span className="inline-flex items-center gap-1.5"><StateMark kind={trusted ? "live" : "idle"} />{t(`nodes.trust.${node.trustState}`)}</span>
      <span>{node.platform} / {node.arch}</span>
      <CopyableIdentifier value={node.nodeId} />
      {!node.isLocal && node.relayRoute && <span data-slot="node-route" className="min-w-0 wrap-anywhere font-mono">{node.relayRoute}</span>}
    </div>
    <div className="flex flex-wrap items-center justify-between gap-2">
      <form className="flex min-w-0 flex-wrap items-center gap-2" aria-busy={busy} onSubmit={event => { event.preventDefault(); void submitRename(nextAlias); }}>
        <label htmlFor={inputId} className="text-xs text-ink2">{t("nodes.alias")}</label>
        <Input id={inputId} className="h-8 w-52 max-w-full text-sm shadow-none" value={inputValue} placeholder={node.nodeName}
          readOnly={unavailable || busy} maxLength={64} onChange={event => {
            const next = event.target.value;
            setDraft(next === currentAlias ? undefined : next);
            setError("");
          }} />
        <Hint text={refusal}><Button type="submit" variant="outline" size="sm" aria-disabled={disabled || undefined}>
          {t(busy ? "nodes.saving" : "nodes.save")}
        </Button></Hint>
        {node.userAlias !== null && <Button type="button" variant="ghost" size="sm" disabled={unavailable || busy}
          onClick={() => void submitRename(null)}>{t("nodes.clearAlias")}</Button>}
      </form>
      {!node.isLocal && trusted && <div className="flex flex-wrap gap-2">
        <Button variant="outline" size="sm" disabled={unavailable} onClick={event => onAction({ kind: "stop", node }, event.currentTarget)}>{t("nodes.stop")}</Button>
        <Button variant="ghost" size="sm" className="text-fail hover:text-fail transition-colors duration-150 motion-reduce:transition-none" disabled={unavailable}
          onClick={event => onAction({ kind: "revoke", node }, event.currentTarget)}>{t("nodes.revoke")}</Button>
      </div>}
    </div>
    {error && <p role="alert" className="mt-2 text-xs text-fail">{error}</p>}
  </li>;
}

export function ExecutionNodesSection({ nodes, network, active = true, ...controls }: Controls & {
  nodes: ExecutionNode[]; network: NodeNetwork; active?: boolean;
}) {
  const { t } = useTranslation("settings");
  const [dialog, setDialog] = useState<NodeAction | null>(null);
  const [busy, setBusy] = useState(false);
  const sending = useRef(false);
  const [error, setError] = useCopyState();
  const [notice, setNotice] = useCopyState();
  const trigger = useRef<HTMLButtonElement>(null);
  const pairButton = useRef<HTMLButtonElement>(null);
  const { api, csrfToken, refresh, unavailable } = controls;

  function open(action: NodeAction, button: HTMLButtonElement) {
    trigger.current = button;
    setError(""); setNotice(""); setDialog(action);
  }

  async function submit({ operation, params }: NodeCommand) {
    if (unavailable || sending.current) return;
    sending.current = true;
    setBusy(true); setError("");
    try {
      const reply = await api.command(operation, params, csrfToken);
      if (operation === "node_stop") {
        const stopped = stopReply.safeParse(reply);
        if (!stopped.success) { setError(() => liveT("nodes.unconfirmedStop")); return; }
        if (!stopped.data.accepted) { setError(() => liveT("nodes.stopRefused")); return; }
        setNotice(() => liveT("nodes.stopRequested"));
      }
      await refresh();
      setDialog(null);
    } catch (failure) {
      setError(() => errorText(failure));
    } finally {
      sending.current = false;
      setBusy(false);
    }
  }

  const online = network.state === "online";
  return <Section title={t("nodes.title")}>
    <div data-slot="node-network" className="border-b pb-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <span className="inline-flex flex-wrap items-center gap-1.5 text-sm font-medium">
          <StateMark kind={online ? "live" : "idle"} />
          {t(network.configured ? `nodes.network.${network.state}` : "nodes.network.unconfigured")}
        </span>
        <Button ref={pairButton} variant="outline" size="sm" disabled={unavailable || busy}
          onClick={event => open({ kind: "pair" }, event.currentTarget)}>{t("nodes.pair")}</Button>
      </div>
      <dl className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-xs text-ink2">
        <div className="flex min-w-0 gap-1.5"><dt>{t("nodes.network.board")}</dt><dd className="min-w-0"><CopyableIdentifier value={network.boardId} /></dd></div>
        {network.relayId && <div className="flex min-w-0 gap-1.5"><dt>{t("nodes.network.relay")}</dt><dd className="min-w-0"><CopyableIdentifier value={network.relayId} /></dd></div>}
        {network.bridgeUrl && <div className="flex min-w-0 gap-1.5"><dt>{t("nodes.network.bridge")}</dt><dd className="min-w-0 wrap-anywhere font-mono">{network.bridgeUrl}</dd></div>}
      </dl>
    </div>
    <ul>{nodes.map(node => <NodeRow key={node.nodeId} node={node} {...controls} unavailable={unavailable || busy} onAction={open} />)}</ul>
    {notice && <p role="status" className="mt-2 text-sm">{notice}</p>}
    <p className="mt-3 text-xs text-ink2"><Trans t={t} i18nKey="nodes.rotate" components={{ command: <code /> }} /></p>
    {active && dialog && <NodeActionDialog action={dialog} busy={busy} unavailable={unavailable}
      trigger={trigger.current?.isConnected ? trigger.current : pairButton.current}
      feedback={error && <p role="alert" className="wrap-anywhere text-sm text-fail">{error}</p>}
      onClose={() => { if (!busy) setDialog(null); }} onSubmit={command => void submit(command)} />}
  </Section>;
}
