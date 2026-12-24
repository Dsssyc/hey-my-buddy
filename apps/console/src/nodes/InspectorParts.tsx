import { ArrowLeftRight, ArrowUpRight } from "lucide-react";
import { useState, type FormEvent, type ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { errorText } from "../api";
import { buddyHash } from "../buddies/navigation";
import { Hint } from "../components/hint";
import { Button } from "../components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "../components/ui/dialog";
import { formatNumber } from "../i18n/format";
import type { PairingDirection } from "./types";

export function InspectorSection({ title, children }: { title: string; children: ReactNode }) {
  return <section className="node-inspector-section">
    <h3>{title}</h3>
    {children}
  </section>;
}

export function Facts({ rows }: { rows: [string, ReactNode][] }) {
  return <dl className="node-facts-card">{rows.map(([label, value]) =>
    <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}</dl>;
}

export function NodeBuddyEntry({ nodeId, enabledCount }: { nodeId: string; enabledCount: number }) {
  const { t } = useTranslation("nodes");
  return <a className="node-buddy-entry" href={buddyHash({ view: "models", nodeId })}>
    <span className="node-buddy-entry-label">{t("manageBuddies")}</span>{" "}
    <span className="node-buddy-entry-meta">
      <span>{t("enabled", { n: formatNumber(enabledCount) })}</span>
      <ArrowUpRight className="size-3.5" aria-hidden="true" />
    </span>
  </a>;
}

export function InlineAlias({
  value: saved,
  placeholder,
  disabled,
  onSave,
}: {
  value: string | null;
  placeholder: string;
  disabled: boolean;
  onSave: (next: string | null) => Promise<boolean>;
}) {
  const { t } = useTranslation("nodes");
  const [draft, setDraft] = useState<string | null>(null);
  const current = saved?.trim() || null;
  const text = draft ?? saved ?? "";
  const next = text.trim() || null;
  const dirty = next !== current;

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!dirty || disabled) return;
    if (await onSave(next)) setDraft(null);
  }

  return <form className="node-fact-alias" onSubmit={event => void submit(event)}>
    <input
      type="text"
      className="node-fact-input"
      aria-label={t("alias")}
      value={text}
      maxLength={64}
      placeholder={placeholder}
      disabled={disabled}
      onChange={event => setDraft(event.target.value)}
      onKeyDown={event => {
        if (event.key === "Escape" && draft !== null) {
          event.preventDefault();
          setDraft(null);
        }
      }}
    />
    <span className="node-fact-alias-action">
      {dirty && <Button size="sm" variant="outline" type="submit" aria-label={t("saveAlias")} disabled={disabled}
        className="px-2 text-xs">{t("save")}</Button>}
    </span>
  </form>;
}

export function DirectionToggle({ value, onChange, disabled }: {
  value: PairingDirection; onChange: (value: PairingDirection) => void; disabled: boolean;
}) {
  const { t } = useTranslation("nodes");
  const bidirectional = value === "bidirectional";
  const label = t(`dispatchDirection.${value}`);
  const toggle = () => onChange(bidirectional ? "one-way" : "bidirectional");
  return <div className="node-direction" data-slot="pairing-direction" data-direction={value}>
    <Hint text={t(`dispatchDirectionHint.${value}`)}>
      <span className="node-direction-status" data-slot="pairing-direction-status">
        <svg className="node-direction-glyph" viewBox="0 0 34 18" width="34" height="18" aria-hidden="true">
          <circle className="node-direction-dot-local" cx="4" cy="9" r="2.75" />
          <g className="node-direction-arrow-out">
            <line x1="9.5" y1="9" x2="23.5" y2="9" />
            <polyline points="20.4,6.2 23.8,9 20.4,11.8" />
          </g>
          <g className="node-direction-arrow-in">
            <line x1="24.5" y1="9" x2="10.5" y2="9" />
            <polyline points="13.6,6.2 10.2,9 13.6,11.8" />
          </g>
          <circle className="node-direction-dot-peer" cx="30" cy="9" r="2.75" />
        </svg>
        <span key={value} className="node-direction-label">{label}</span>
      </span>
    </Hint>
    <Hint text={t("switchDirection")}>
      <Button type="button" variant="outline" size="icon-sm" className="node-direction-switch"
        aria-label={t("switchDirection")} aria-pressed={bidirectional} disabled={disabled} onClick={toggle}>
        <ArrowLeftRight className="node-direction-switch-icon size-3.5" aria-hidden="true" />
      </Button>
    </Hint>
  </div>;
}

export function ConfirmNodeAction({ active, title, description, label, busy, canWrite, error, onCancel, onConfirm, trigger }: {
  active: boolean; title: string; description: string; label: string; busy: boolean; canWrite: boolean;
  onCancel: () => void; onConfirm: () => void; trigger: HTMLElement; error?: unknown;
}) {
  const { t } = useTranslation("nodes");
  return <Dialog open={active} onOpenChange={open => { if (!open && !busy) onCancel(); }}>
    <DialogContent onCloseAutoFocus={event => {
      event.preventDefault();
      if (trigger.isConnected && !trigger.matches(":disabled")) trigger.focus();
      else trigger.closest("aside")?.focus();
    }}>
      <DialogHeader><DialogTitle>{title}</DialogTitle><DialogDescription>{description}</DialogDescription></DialogHeader>
      {error != null && <p role="alert" className="text-sm text-fail">{errorText(error)}</p>}
      <DialogFooter>
        <Button variant="outline" disabled={busy} onClick={onCancel}>{t("cancel")}</Button>
        <Button variant="destructive" disabled={!canWrite} onClick={onConfirm}>{label}</Button>
      </DialogFooter>
    </DialogContent>
  </Dialog>;
}
