import type { MouseEvent } from "react";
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

export function ConcurrencyUsage({ group, className }: { group: ConcurrencyGroup; className?: string }) {
  const { t } = useTranslation("buddies");
  const { active, effectiveLimit: limit } = group;
  return <span className="flex min-w-0 items-center gap-2 text-xs text-ink2 tabular-nums">
    <span role="meter" aria-label={t("limits.occupancy")}
      aria-valuemin={0} aria-valuemax={limit} aria-valuenow={Math.min(active, limit)}
      aria-valuetext={t("limits.inUse", { active: formatNumber(active), limit: formatNumber(limit) })}
      data-slot="concurrency-meter" className={cn("h-1.5 min-w-6 bg-line", className)}>
      <span className={cn("block h-full transition-[width] duration-150 motion-reduce:transition-none", active >= limit ? "bg-hand-mark" : "bg-live")}
        style={{ width: `${Math.min(active / limit, 1) * 100}%` }} />
    </span>
    <span aria-hidden="true" className="whitespace-nowrap">{formatNumber(active)} / {formatNumber(limit)}</span>
  </span>;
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
  return <div data-slot="model-concurrency" className="flex min-w-0 items-center gap-2.5 text-xs text-ink2">
    <Hint text={label}>
      <a href={buddyHash(location)} aria-label={group.name} onClick={open}
        className="inline-flex items-center rounded-sm py-0.5 text-ink2 outline-none transition-colors duration-150 hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring motion-reduce:transition-none">
        <ConcurrencyUsage group={group} className="w-12" />
      </a>
    </Hint>
    {coolingUntil && <Hint text={t("limits.coolingUntil", { time: formatCoolingTime(Date.parse(coolingUntil)) })}>
      <span data-slot="model-cooling-dot" className="size-2 shrink-0 rounded-full bg-hand-mark"
        aria-label={t("limits.coolingUntil", { time: formatCoolingTime(Date.parse(coolingUntil)) })} />
    </Hint>}
  </div>;
}
