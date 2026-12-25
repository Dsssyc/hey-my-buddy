import type { MouseEvent, ReactNode } from "react";
import { cn } from "cn";
import { useTranslation } from "react-i18next";
import { Hint } from "@/components/hint";
import { formatCoolingTime, formatNumber } from "../i18n/format";
import type { ConcurrencyGroup } from "../types";
import { buddyHash, type BuddyLocation } from "./navigation";

export function CoolingTime({ until, className }: { until: string; className?: string }) {
  const { t } = useTranslation("buddies");
  return <time dateTime={until} data-slot="cooling-time" className={cn("text-hand tabular-nums", className)}>
    {t("limits.coolingUntil", { time: formatCoolingTime(Date.parse(until)) })}
  </time>;
}

function UsageMeter({ active, limit, className, children }: {
  active: number; limit: number; className?: string; children: ReactNode;
}) {
  const { t } = useTranslation("buddies");
  const state = active >= limit ? "full" : active > 0 ? "active" : "idle";
  return <span role="meter" aria-label={t("limits.occupancy")}
    aria-valuemin={0} aria-valuemax={limit} aria-valuenow={Math.min(active, limit)}
    aria-valuetext={t("limits.inUse", { active: formatNumber(active), limit: formatNumber(limit) })}
    data-slot="concurrency-meter" data-state={state}
    className={cn("text-xs tabular-nums",
      state === "full" ? "font-medium text-hand" : state === "active" ? "font-medium text-live" : "text-ink3",
      className)}>
    {children}
  </span>;
}

function UsageDot({ active, limit }: { active: number; limit: number }) {
  return <span data-slot="concurrency-status-dot" aria-hidden="true" className={cn("size-2 shrink-0 rounded-full",
    active >= limit ? "bg-hand-mark" : active > 0 && "bg-live state-breathe")} />;
}

export function ConcurrencyUsage({ group, tight = false, className }: {
  group: ConcurrencyGroup; tight?: boolean; className?: string;
}) {
  const { active, effectiveLimit: limit } = group;
  return <UsageMeter active={active} limit={limit}
    className={cn("inline-flex items-center justify-end gap-1.5", className)}>
    <UsageDot active={active} limit={limit} />
    <span aria-hidden="true" data-slot="concurrency-count" className="whitespace-nowrap">
      {formatNumber(active)}{tight ? "/" : " / "}{formatNumber(limit)}
    </span>
  </UsageMeter>;
}

export function ConcurrencySlots({ group }: { group: ConcurrencyGroup }) {
  const { t } = useTranslation("buddies");
  const { active, effectiveLimit: limit } = group;
  return <UsageMeter active={active} limit={limit} className="inline-flex min-w-0 flex-wrap items-center gap-x-2.5 gap-y-1.5">
    {limit <= 12 ? <span aria-hidden="true" className="flex min-w-0 flex-wrap items-center gap-1.5">
      {Array.from({ length: limit }, (_, index) => {
        const state = active >= limit ? "full" : index < active ? "active" : "idle";
        return <span key={index} data-slot="concurrency-slot" data-state={state}
          className={cn("h-3 w-5 shrink-0 rounded-[2px] border",
            state === "full" ? "border-hand-mark bg-hand-mark"
              : state === "active" ? "border-live bg-live state-breathe" : "border-line2 bg-transparent")} />;
      })}
    </span> : <span aria-hidden="true" className="inline-flex items-center gap-1.5">
      <UsageDot active={active} limit={limit} />
      {t(active >= limit ? "limits.usage.full" : active > 0 ? "limits.usage.active" : "limits.usage.idle")}
    </span>}
    <span aria-hidden="true" className="whitespace-nowrap">{formatNumber(active)} / {formatNumber(limit)}</span>
  </UsageMeter>;
}

export function ModelConcurrencyCompact({
  group,
  coolingUntil,
  onNavigate,
}: {
  group: ConcurrencyGroup;
  coolingUntil: string | null;
  onNavigate: (location: BuddyLocation) => void;
}) {
  const { t } = useTranslation("buddies");
  const location: BuddyLocation = { view: "limits", limitSection: "concurrency", target: group.groupId };
  function open(event: MouseEvent<HTMLAnchorElement>) {
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    onNavigate(location);
  }
  const label = group.members.length > 1
    ? `${group.name} · ${t("limits.shared", { n: formatNumber(group.members.length) })}`
    : group.name;
  return <div data-slot="model-concurrency" className="grid min-w-0 sm:w-full grid-cols-[minmax(0,1fr)_0.5rem] items-center gap-2 text-xs">
    <Hint text={label}>
      <a href={buddyHash(location)} aria-label={group.name} onClick={open}
        className="inline-flex min-w-0 justify-end rounded-sm py-0.5 text-ink2 outline-none transition-colors duration-150 hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring motion-reduce:transition-none">
        <ConcurrencyUsage group={group} className="w-full" />
      </a>
    </Hint>
    {coolingUntil && <Hint text={t("limits.coolingUntil", { time: formatCoolingTime(Date.parse(coolingUntil)) })}>
      <span data-slot="model-cooling-dot" className="size-2 shrink-0 rounded-full bg-hand-mark"
        aria-label={t("limits.coolingUntil", { time: formatCoolingTime(Date.parse(coolingUntil)) })} />
    </Hint>}
  </div>;
}
