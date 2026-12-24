import { ArrowUpRight, Check, ChevronDown, Globe, RefreshCw } from "lucide-react";
import { useEffect, useId, useMemo, useRef, useState, type FormEvent, type KeyboardEvent, type ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { cn } from "cn";
import { errorText } from "../api";
import { buddyHash } from "../buddies/navigation";
import { Hint } from "../components/hint";
import { Button } from "../components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "../components/ui/dialog";
import { Input } from "../components/ui/input";
import { Popover, PopoverContent, PopoverTrigger } from "../components/ui/popover";
import { ScrollArea } from "../components/ui/scroll-area";
import { StateMark } from "../components/ui/state-mark";
import { formatNumber } from "../i18n/format";
import type { BridgeView } from "../types";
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

const BRIDGE_SEARCH_THRESHOLD = 6;

function bridgeStateMark(state: BridgeView["state"]): "live" | "fail" | "idle" {
  return state === "online" ? "live" : state === "error" ? "fail" : "idle";
}

function bridgeHost(bridge: BridgeView): string | null {
  return bridge.bridgeUrl?.replace(/^https?:\/\//, "") ?? null;
}

export function BridgePicker({ bridges, value, onChange, active = true }: {
  bridges: BridgeView[]; value: string | undefined; onChange: (bridgeId: string) => void; active?: boolean;
}) {
  const { t } = useTranslation("nodes");
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const listboxId = useId();
  const triggerRef = useRef<HTMLButtonElement>(null);
  const listRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!active || bridges.length < 2) {
      setOpen(false);
      setQuery("");
    }
  }, [active, bridges.length]);

  const selected = bridges.find(item => item.bridgeId === value) ?? bridges[0];
  const filtered = useMemo(() => {
    const needle = query.trim().toLowerCase();
    if (!needle) return bridges;
    return bridges.filter(item =>
      [item.label ?? "", bridgeHost(item) ?? "", item.bridgeId].some(field => field.toLowerCase().includes(needle)));
  }, [bridges, query]);

  if (bridges.length < 2 || !selected) return null;

  const labelOf = (item: BridgeView) => item.label || bridgeHost(item) || t("bridge");
  const selectedLabel = labelOf(selected);
  const showSearch = bridges.length > BRIDGE_SEARCH_THRESHOLD || query.length > 0;

  function choose(next: string) {
    onChange(next);
    setOpen(false);
    setQuery("");
    requestAnimationFrame(() => triggerRef.current?.focus());
  }

  function onListKeyDown(event: KeyboardEvent<HTMLDivElement>) {
    if (event.key !== "ArrowDown" && event.key !== "ArrowUp" && event.key !== "Home" && event.key !== "End") return;
    const options = Array.from(listRef.current?.querySelectorAll<HTMLButtonElement>('[role="option"]') ?? []);
    if (!options.length) return;
    event.preventDefault();
    const index = options.indexOf(document.activeElement as HTMLButtonElement);
    const next = event.key === "Home" ? 0
      : event.key === "End" ? options.length - 1
        : event.key === "ArrowDown" ? (index + 1 + options.length) % options.length
          : (index - 1 + options.length) % options.length;
    options[next]?.focus();
  }

  return <Popover open={open} onOpenChange={next => { setOpen(next); if (!next) setQuery(""); }}>
    <PopoverTrigger asChild>
      <Button ref={triggerRef} type="button" variant="outline" size="default"
        data-slot="pairing-bridge-picker" data-selected-bridge-id={selected.bridgeId}
        aria-label={`${t("pairingBridge")}: ${selectedLabel}`}
        aria-haspopup="listbox" aria-expanded={open} aria-controls={open ? listboxId : undefined}
        className="node-bridge-trigger w-full justify-between shadow-none">
        <span className="flex min-w-0 flex-1 items-center gap-2">
          <Globe className="node-bridge-icon size-3.5 shrink-0" data-state={selected.state} aria-hidden="true" />
          <span className="min-w-0 truncate text-sm font-medium text-foreground">{selectedLabel}</span>
        </span>
        <ChevronDown className={cn("size-3.5 shrink-0 text-ink3 transition-transform duration-150 motion-reduce:transition-none",
          open && "rotate-180")} aria-hidden="true" />
      </Button>
    </PopoverTrigger>
    <PopoverContent align="start" sideOffset={4} aria-label={t("pairingBridge")}
      className="w-[var(--radix-popover-trigger-width)] min-w-60 p-0" data-slot="pairing-bridge-popover">
      {showSearch && <div className="border-b p-2">
        <Input type="search" value={query} autoFocus onChange={event => setQuery(event.target.value)}
          onKeyDown={event => {
            if (event.key === "ArrowDown" && !event.nativeEvent.isComposing) {
              const first = listRef.current?.querySelector<HTMLButtonElement>('[role="option"]');
              if (first) { event.preventDefault(); first.focus(); }
            }
          }}
          aria-label={t("searchBridges")} placeholder={t("searchBridges")}
          className="h-7 text-xs shadow-none" />
      </div>}
      <ScrollArea className="max-h-60" viewportProps={{ className: "max-h-60 [&>div]:block!" }}>
        <div id={listboxId} ref={listRef} role="listbox" aria-label={t("pairingBridge")} onKeyDown={onListKeyDown} className="py-1">
          {filtered.map(item => {
            const current = item.bridgeId === selected.bridgeId;
            const host = bridgeHost(item);
            return <button key={item.bridgeId} type="button" role="option" aria-selected={current}
              data-slot="pairing-bridge-option" data-option-bridge-id={item.bridgeId}
              onClick={() => choose(item.bridgeId)}
              className={cn("flex w-full flex-col gap-0.5 px-3 py-2 text-left outline-none transition-colors duration-150 hover:bg-sunk focus-visible:bg-sunk motion-reduce:transition-none",
                current && "bg-selected-row")}>
              <span className="flex w-full min-w-0 items-center gap-2 text-xs">
                <StateMark kind={bridgeStateMark(item.state)} />
                <span className={cn("min-w-0 flex-1 truncate text-foreground", current && "font-medium")}>{labelOf(item)}</span>
                <span className={cn("shrink-0 text-xs",
                  item.state === "online" ? "text-live" : item.state === "error" ? "text-fail" : "text-ink3")}>
                  {t(item.state)}
                </span>
                {current && <Check className="size-3.5 shrink-0 text-foreground" aria-hidden="true" />}
              </span>
              {host && item.label && <span className="truncate pl-4 font-mono text-xs text-ink3">{host}</span>}
            </button>;
          })}
          {!filtered.length && <p className="px-3 py-2 text-xs text-ink3">{t("noMatchingBridges")}</p>}
        </div>
      </ScrollArea>
    </PopoverContent>
  </Popover>;
}

export function DirectionToggle({ value, onChange, disabled }: {
  value: PairingDirection; onChange: (value: PairingDirection) => void; disabled: boolean;
}) {
  const { t } = useTranslation("nodes");
  const bidirectional = value === "bidirectional";
  const label = t(`dispatchDirection.${value}`);
  const toggle = () => onChange(bidirectional ? "one-way" : "bidirectional");
  return <div className="node-direction-row" data-slot="pairing-direction" data-direction={value}>
    <Hint text={t(`dispatchDirectionHint.${value}`)}>
      <span className="node-direction-status" data-slot="pairing-direction-status">
        <svg className="node-direction-glyph" viewBox="0 0 36 18" width="36" height="18" aria-hidden="true">
          <circle className="node-direction-dot-local" cx="4" cy="9" r="2.75" />
          <g className="node-direction-arrow-out">
            <line x1="10" y1="9" x2="25" y2="9" />
            <polyline points="21.8,6.2 25.3,9 21.8,11.8" />
          </g>
          <g className="node-direction-arrow-in">
            <line x1="26" y1="9" x2="11" y2="9" />
            <polyline points="14.2,6.2 10.7,9 14.2,11.8" />
          </g>
          <circle className="node-direction-dot-peer" cx="32" cy="9" r="2.0" />
        </svg>
        <span key={value} className="node-direction-label">{label}</span>
      </span>
    </Hint>
    <Button type="button" variant="ghost" size="sm" className="node-direction-switch"
      aria-label={t("switchDirection")} aria-pressed={bidirectional} disabled={disabled} onClick={toggle}>
      <RefreshCw className="node-direction-switch-icon size-3.5" aria-hidden="true" />
      <span>{t("switchShort")}</span>
    </Button>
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
