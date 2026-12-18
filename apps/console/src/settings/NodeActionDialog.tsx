import { useId, useState, type FormEvent, type ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { Button } from "../components/ui/button";
import { Checkbox } from "../components/ui/checkbox";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogTitle } from "../components/ui/dialog";
import { Input } from "../components/ui/input";
import type { ExecutionNode } from "../types";

export type NodeAction = { kind: "pair" } | { kind: "stop" | "revoke"; node: ExecutionNode };
type PairFields = { nodeId: string; nodeName: string; nodeAlias?: string; relayRoute: string; token: string };
export type NodeCommand =
  | { operation: "node_pair"; params: PairFields }
  | { operation: "node_stop"; params: { nodeId: string; requireIdle: boolean } }
  | { operation: "node_revoke"; params: { nodeId: string } };

const PAIR_FIELDS = [
  { key: "nodeId", formName: "nodeId", required: true, maxLength: 64 },
  { key: "nodeName", formName: "declaredNodeName", required: true, maxLength: 64 },
  { key: "nodeAlias", formName: "nodeAlias", required: false, maxLength: 64 },
  { key: "relayRoute", formName: "relayRoute", required: true, maxLength: 128 },
  { key: "token", formName: "token", required: true, maxLength: 64 },
] as const;

export function NodeActionDialog({ action, busy, unavailable, feedback, onClose, onSubmit, trigger }: {
  action: NodeAction; busy: boolean; unavailable: boolean; feedback: ReactNode; trigger: HTMLButtonElement | null;
  onClose: () => void; onSubmit: (command: NodeCommand) => void;
}) {
  const { t } = useTranslation("settings");
  const id = useId();
  const [requireIdle, setRequireIdle] = useState(true);
  const pairing = action.kind === "pair";

  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (busy || unavailable) return;
    if (action.kind === "pair") {
      const form = event.currentTarget;
      const values = new FormData(form);
      const token = String(values.get("token")).trim();
      const alias = String(values.get("nodeAlias") ?? "").trim();
      (form.elements.namedItem("token") as HTMLInputElement).value = "";
      onSubmit({ operation: "node_pair", params: {
        nodeId: String(values.get("nodeId")).trim(),
        nodeName: String(values.get("declaredNodeName")).trim(),
        ...(alias ? { nodeAlias: alias } : {}),
        relayRoute: String(values.get("relayRoute")).trim(),
        token,
      } });
    } else if (action.kind === "stop") {
      onSubmit({ operation: "node_stop", params: { nodeId: action.node.nodeId, requireIdle } });
    } else {
      onSubmit({ operation: "node_revoke", params: { nodeId: action.node.nodeId } });
    }
  }

  return <Dialog open onOpenChange={open => { if (!open) onClose(); }}>
    <DialogContent className="max-h-[calc(100dvh-2rem)] overflow-y-auto" {...(pairing ? { "aria-describedby": undefined } : {})}
      onCloseAutoFocus={event => { event.preventDefault(); if (trigger?.isConnected) trigger.focus(); }}>
      <DialogTitle>{pairing ? t("nodes.pair") : t(action.kind === "stop" ? "nodes.stopTitle" : "nodes.revokeTitle", { alias: action.node.alias })}</DialogTitle>
      {!pairing && <DialogDescription>{t(action.kind === "stop" ? "nodes.stopWarning" : "nodes.revokeWarning")}</DialogDescription>}
      <form onSubmit={submit} aria-busy={busy} autoComplete="off" className="space-y-4">
        {pairing && PAIR_FIELDS.map(field => <div className="grid gap-1.5" key={field.key}>
          <label htmlFor={`${id}-${field.key}`} className="text-sm">{t(`nodes.field.${field.key}`)}</label>
          <Input id={`${id}-${field.key}`} name={field.formName} type={field.key === "token" ? "password" : "text"}
            required={field.required} disabled={busy || unavailable} maxLength={field.maxLength}
            placeholder={field.key === "nodeAlias" ? t("nodes.field.nodeAliasPlaceholder") : undefined}
            autoComplete={field.key === "token" ? "new-password" : "off"} spellCheck={false} />
        </div>)}
        {action.kind === "stop" && <label className="flex items-center gap-2 text-sm">
          <Checkbox checked={requireIdle} disabled={busy || unavailable} onCheckedChange={checked => setRequireIdle(checked === true)} />
          {t("nodes.requireIdle")}
        </label>}
        {feedback}
        <DialogFooter>
          <Button type="button" variant="outline" disabled={busy} onClick={onClose}>{t("nodes.cancel")}</Button>
          <Button type="submit" variant={pairing ? "default" : "destructive"} disabled={busy || unavailable}>
            {t(pairing ? "nodes.pair" : action.kind === "stop" ? "nodes.stop" : "nodes.revoke")}
          </Button>
        </DialogFooter>
      </form>
    </DialogContent>
  </Dialog>;
}
