import i18n from "i18next";
import { useId, useState } from "react";
import { useTranslation } from "react-i18next";
import { ApiError, errorText, type ConsoleApi } from "../api";
import { Hint } from "../components/hint";
import { CopyableIdentifier } from "../components/CopyableIdentifier";
import { Button } from "../components/ui/button";
import { Input } from "../components/ui/input";
import { useCopyState } from "../i18n/use-copy-state";
import type { UserPolicyPublication } from "../draft";
import type { ExecutionNode } from "../types";
import { Section } from "./Section";

const liveT = i18n.getFixedT(null, "settings");

type Controls = {
  api: ConsoleApi;
  csrfToken: string;
  refresh: () => Promise<unknown>;
  unavailable: boolean;
};

function NodeRow({ node, api, csrfToken, refresh, unavailable }: Controls & { node: ExecutionNode }) {
  const { t } = useTranslation("settings");
  const inputId = useId();
  const [draft, setDraft] = useState<string>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useCopyState();
  const alias = (draft ?? node.alias).trim();
  const disabled = unavailable || busy || !alias || alias === node.alias;
  const refusal = unavailable ? t("nodes.disconnected") : busy ? undefined
    : !alias ? t("nodes.emptyAlias") : alias === node.alias ? t("nodes.unchanged") : undefined;

  async function save() {
    if (disabled) return;
    setBusy(true);
    setError("");
    try {
      await api.command("user_policy_publish", {
        commandId: crypto.randomUUID(),
        nodeSettings: [{ nodeId: node.nodeId, alias }],
      } satisfies UserPolicyPublication, csrfToken);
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

  return <li className="min-w-0 border-b py-3 first:pt-0 last:border-b-0 last:pb-0">
    <div className="mb-2 flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-ink3">
      {node.isLocal && <span>{t("nodes.local")}</span>}
      <span>{node.platform} / {node.arch}</span>
      <CopyableIdentifier value={node.nodeId} />
    </div>
    <form className="flex flex-wrap items-center gap-2" aria-busy={busy} onSubmit={event => { event.preventDefault(); void save(); }}>
      <label htmlFor={inputId}>{t("nodes.alias")}</label>
      <Input id={inputId} className="h-8 w-52" value={draft ?? node.alias} readOnly={unavailable || busy}
        onChange={event => { setDraft(event.target.value); setError(""); }} />
      <Hint text={refusal}><Button type="submit" variant="outline" size="sm" aria-disabled={disabled || undefined}>
        {t(busy ? "nodes.saving" : "nodes.save")}
      </Button></Hint>
    </form>
    {error && <p role="alert" className="mt-2 text-xs text-fail">{error}</p>}
  </li>;
}

export function ExecutionNodesSection({ nodes, ...controls }: Controls & { nodes: ExecutionNode[] }) {
  const { t } = useTranslation("settings");
  return <Section title={t("nodes.title")}>
    <ul>{nodes.map(node => <NodeRow key={node.nodeId} node={node} {...controls} />)}</ul>
  </Section>;
}
