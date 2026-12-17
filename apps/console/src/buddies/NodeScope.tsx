import { useId, useMemo, useRef, useState, type KeyboardEvent } from "react";
import { cn } from "cn";
import { Check, ChevronDown, Layers, Server } from "lucide-react";
import { useTranslation } from "react-i18next";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { ScrollArea } from "@/components/ui/scroll-area";
import { StateMark } from "@/components/ui/state-mark";
import type { ExecutionNode } from "../types";

const SEARCH_THRESHOLD = 6;

export function NodeScope({ nodes, value, includeAll = false, onChange }: {
  nodes: ExecutionNode[]; value: string | undefined; includeAll?: boolean; onChange: (nodeId: string | undefined) => void;
}) {
  const { t } = useTranslation(["buddies", "settings"]);
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const listboxId = useId();
  const triggerRef = useRef<HTMLButtonElement>(null);
  const listRef = useRef<HTMLDivElement>(null);

  const selected = nodes.find(node => node.nodeId === value);
  const filtered = useMemo(() => {
    const needle = query.trim().toLowerCase();
    if (!needle) return nodes;
    return nodes.filter(node =>
      [node.alias, node.nodeName, node.platform, node.arch].some(field => field.toLowerCase().includes(needle)));
  }, [nodes, query]);

  if (nodes.length < 2) return null;

  const showSearch = nodes.length > SEARCH_THRESHOLD || query.length > 0;
  const triggerLabel = selected ? selected.alias : t("nodeScope.all");
  const isRemoteSelected = selected !== undefined && !selected.isLocal;
  const isRevokedSelected = selected?.trustState === "revoked";

  function choose(next: string | undefined) {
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
      <Button ref={triggerRef} type="button" variant="outline" size="sm"
        data-slot="node-scope"
        aria-label={`${t("nodeScope.label")}: ${triggerLabel}`}
        aria-haspopup="listbox" aria-expanded={open} aria-controls={open ? listboxId : undefined}
        className="h-8 max-w-[240px] gap-2 bg-card px-2.5 text-xs font-medium text-foreground shadow-none">
        {selected
          ? <Server size={13} aria-hidden="true" className={cn("shrink-0", isRevokedSelected ? "text-ink3" : isRemoteSelected ? "text-live" : "text-ink2")} />
          : <Layers size={13} aria-hidden="true" className="shrink-0 text-ink2" />}
        <span className="min-w-0 truncate">{triggerLabel}</span>
        {!selected && <span className="shrink-0 text-xs font-normal text-ink3 tabular-nums">{nodes.length}</span>}
        <ChevronDown size={13} aria-hidden="true" className={cn("shrink-0 text-ink3 transition-transform duration-150 motion-reduce:transition-none", open && "rotate-180")} />
      </Button>
    </PopoverTrigger>
    <PopoverContent align="start" sideOffset={4} aria-label={t("nodeScope.label")} className="w-72 p-0" data-slot="node-scope-popover">
      {showSearch && <div className="border-b p-2">
        <Input type="search" value={query} autoFocus onChange={event => setQuery(event.target.value)}
          onKeyDown={event => {
            if (event.key === "ArrowDown") {
              const first = listRef.current?.querySelector<HTMLButtonElement>('[role="option"]');
              if (first) { event.preventDefault(); first.focus(); }
            }
          }}
          aria-label={t("nodeScope.search")} placeholder={t("nodeScope.search")}
          className="h-7 text-xs shadow-none" />
      </div>}
      <ScrollArea className="max-h-72" viewportProps={{ className: "max-h-72 [&>div]:block!" }}>
        <div id={listboxId} ref={listRef} role="listbox" aria-label={t("nodeScope.label")} onKeyDown={onListKeyDown} className="py-1">
          {includeAll && !query.trim() && <>
            <button type="button" role="option" aria-selected={value === undefined}
              onClick={() => choose(undefined)}
              className={cn("flex w-full items-center gap-2 px-3 py-2 text-left text-xs outline-none transition-colors duration-150 hover:bg-sunk focus-visible:bg-sunk motion-reduce:transition-none",
                value === undefined && "bg-selected-row font-medium text-foreground")}>
              <Layers size={13} aria-hidden="true" className="shrink-0 text-ink2" />
              <span className="min-w-0 flex-1 truncate">{t("nodeScope.all")}</span>
              <span className="text-xs text-ink3 tabular-nums">{nodes.length}</span>
              {value === undefined && <Check size={13} aria-hidden="true" className="shrink-0 text-foreground" />}
            </button>
            <div className="my-1 border-t" role="separator" />
          </>}
          {filtered.map(node => {
            const active = node.nodeId === value;
            const trusted = node.trustState === "active";
            const aliased = node.userAlias !== null && node.userAlias !== node.nodeName;
            return <button key={node.nodeId} type="button" role="option" aria-selected={active}
              data-slot="node-scope-option" data-node-id={node.nodeId}
              onClick={() => choose(node.nodeId)}
              className={cn("flex w-full flex-col gap-0.5 px-3 py-2 text-left outline-none transition-colors duration-150 hover:bg-sunk focus-visible:bg-sunk motion-reduce:transition-none",
                active && "bg-selected-row")}>
              <span className="flex w-full min-w-0 items-center gap-2 text-xs">
                <StateMark kind={trusted ? "live" : "idle"} />
                <span className={cn("min-w-0 flex-1 truncate", active ? "font-medium text-foreground" : "text-foreground")}>{node.alias}</span>
                <span className={cn("shrink-0 text-xs", !trusted ? "text-ink3" : node.isLocal ? "text-ink3" : "text-live")}>
                  {t(!trusted ? "settings:nodes.trust.revoked" : node.isLocal ? "settings:nodes.local" : "settings:nodes.remote")}
                </span>
                {active && <Check size={13} aria-hidden="true" className="shrink-0 text-foreground" />}
              </span>
              <span className="flex w-full min-w-0 items-center gap-1.5 pl-4 text-xs text-ink3">
                <span className="truncate">{node.platform} / {node.arch}</span>
                {aliased && <span className="truncate">· {t("nodeScope.originalName", { name: node.nodeName })}</span>}
              </span>
            </button>;
          })}
          {!filtered.length && <p className="px-3 py-4 text-center text-xs text-ink3">{t("nodeScope.noMatches")}</p>}
        </div>
      </ScrollArea>
    </PopoverContent>
  </Popover>;
}
