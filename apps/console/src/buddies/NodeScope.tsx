import { useEffect, useId, useMemo, useRef, useState, type KeyboardEvent } from "react";
import { cn } from "cn";
import { Check, ChevronDown, Server } from "lucide-react";
import { useTranslation } from "react-i18next";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { ScrollArea } from "@/components/ui/scroll-area";
import { StateMark } from "@/components/ui/state-mark";
import { formatNumber } from "../i18n/format";
import type { ExecutionNode } from "../types";

const SEARCH_THRESHOLD = 6;

export function NodeScope({ nodes, value, onChange, enabledCountByNode, active = true }: {
  nodes: ExecutionNode[];
  value: string | undefined;
  onChange: (nodeId: string) => void;
  enabledCountByNode?: ReadonlyMap<string, number>;
  active?: boolean;
}) {
  const { t } = useTranslation(["buddies", "settings"]);
  const [open, setOpen] = useState(false);
  const [query, setQuery] = useState("");
  const listboxId = useId();
  const triggerRef = useRef<HTMLButtonElement>(null);
  const listRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    if (!active) {
      setOpen(false);
      setQuery("");
    }
  }, [active]);

  const selected = nodes.find(node => node.nodeId === value) ?? nodes.find(node => node.isLocal) ?? nodes[0];
  const filtered = useMemo(() => {
    const needle = query.trim().toLowerCase();
    if (!needle) return nodes;
    return nodes.filter(node =>
      [node.alias, node.nodeName, node.platform, node.arch].some(field => field.toLowerCase().includes(needle)));
  }, [nodes, query]);

  if (nodes.length < 2 || !selected) return null;

  const showSearch = nodes.length > SEARCH_THRESHOLD || query.length > 0;
  const isRemoteSelected = !selected.isLocal;
  const isRevokedSelected = selected.trustState === "revoked";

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
      <Button ref={triggerRef} type="button" variant="outline" size="sm"
        data-slot="node-scope"
        aria-label={`${t("nodeScope.label")}: ${selected.alias}`}
        aria-haspopup="listbox" aria-expanded={open} aria-controls={open ? listboxId : undefined}
        className="h-8 max-w-[240px] gap-2 bg-card px-2.5 text-xs font-medium text-foreground shadow-none">
        <Server size={13} aria-hidden="true" className={cn("shrink-0", isRevokedSelected ? "text-ink3" : isRemoteSelected ? "text-live" : "text-ink2")} />
        <span className="min-w-0 truncate">{selected.alias}</span>
        <ChevronDown size={13} aria-hidden="true" className={cn("shrink-0 text-ink3 transition-transform duration-150 motion-reduce:transition-none", open && "rotate-180")} />
      </Button>
    </PopoverTrigger>
    <PopoverContent align="start" sideOffset={4} aria-label={t("nodeScope.label")} className="w-76 p-0" data-slot="node-scope-popover">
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
          {filtered.map(node => {
            const current = node.nodeId === selected.nodeId;
            const trusted = node.trustState === "active";
            const aliased = node.userAlias !== null && node.userAlias !== node.nodeName;
            const enabledCount = enabledCountByNode?.get(node.nodeId);
            return <button key={node.nodeId} type="button" role="option" aria-selected={current}
              data-slot="node-scope-option" data-node-id={node.nodeId}
              onClick={() => choose(node.nodeId)}
              className={cn("flex w-full flex-col gap-0.5 px-3 py-2 text-left outline-none transition-colors duration-150 hover:bg-sunk focus-visible:bg-sunk motion-reduce:transition-none",
                current && "bg-selected-row")}>
              <span className="flex w-full min-w-0 items-center gap-2 text-xs">
                <StateMark kind={trusted ? "live" : "idle"} />
                <span className={cn("min-w-0 flex-1 truncate", current ? "font-medium text-foreground" : "text-foreground")}>{node.alias}</span>{" "}
                {enabledCount !== undefined && <span className={cn("shrink-0 text-xs tabular-nums", enabledCount > 0 ? "text-ink2" : "text-ink3")}>
                  {t("nodeScope.enabledCount", { n: formatNumber(enabledCount) })}
                </span>}{" "}
                <span className={cn("shrink-0 text-xs", !trusted ? "text-ink3" : node.isLocal ? "text-ink3" : "text-live")}>
                  {t(!trusted ? "settings:nodes.trust.revoked" : node.isLocal ? "settings:nodes.local" : "settings:nodes.remote")}
                </span>
                {current && <Check size={13} aria-hidden="true" className="shrink-0 text-foreground" />}
              </span>{" "}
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
