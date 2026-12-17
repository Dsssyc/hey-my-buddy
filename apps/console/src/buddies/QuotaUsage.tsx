import type { MouseEvent } from "react";
import { cn } from "cn";
import { useTranslation } from "react-i18next";
import { Hint } from "@/components/hint";
import { formatCoolingTime, formatNumber } from "../i18n/format";
import type { QuotaGroup } from "../types";
import { buddyHash, type BuddyLocation } from "./navigation";

export function CoolingTime({ until }: { until: string }) {
  const { t } = useTranslation("buddies");
  return <time dateTime={until} data-slot="quota-cooling-time" className="text-hand tabular-nums">{t("quota.coolingUntil", { time: formatCoolingTime(Date.parse(until)) })}</time>;
}

export function QuotaUsage({ group, className }: { group: QuotaGroup; className?: string }) {
  const { t } = useTranslation("buddies");
  const { active, effectiveLimit: limit } = group;
  return <span className="flex min-w-0 items-center gap-2 text-xs text-ink2 tabular-nums">
    <span role="meter" aria-label={t("quota.occupancy")}
      aria-valuemin={0} aria-valuemax={limit} aria-valuenow={Math.min(active, limit)}
      aria-valuetext={t("quota.inUse", { active: formatNumber(active), limit: formatNumber(limit) })}
      data-slot="quota-meter" className={cn("h-1.5 min-w-6 bg-line", className)}>
      <span className={cn("block h-full transition-[width] duration-150 motion-reduce:transition-none", active >= limit ? "bg-hand-mark" : "bg-live")}
        style={{ width: `${Math.min(active / limit, 1) * 100}%` }} />
    </span>
    <span aria-hidden="true" className="whitespace-nowrap">{formatNumber(active)} / {formatNumber(limit)}</span>
  </span>;
}

export function ModelQuota({ group, cooling, onNavigate, compact = false }: {
  group: QuotaGroup; cooling: boolean; onNavigate: (location: BuddyLocation) => void; compact?: boolean;
}) {
  const { t } = useTranslation("buddies");
  const location: BuddyLocation = { view: "quota", target: group.groupId };
  function open(event: MouseEvent<HTMLAnchorElement>) {
    if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    onNavigate(location);
  }
  if (compact) {
    const label = group.members.length > 1
      ? `${group.name} · ${t("quota.shared", { n: formatNumber(group.members.length) })}`
      : group.name;
    return <div data-slot="model-quota" className="flex min-w-0 items-center gap-2 text-xs text-ink2">
      <Hint text={label}>
        <a href={buddyHash(location)} aria-label={group.name} onClick={open}
          className="inline-flex items-center rounded-sm py-0.5 text-ink2 outline-none transition-colors duration-150 hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring motion-reduce:transition-none">
          <QuotaUsage group={group} className="w-12" />
        </a>
      </Hint>
      {cooling && <CoolingTime until={group.coolingUntil!} />}
    </div>;
  }
  return <div data-slot="model-quota" className="flex min-w-0 flex-wrap items-center gap-x-2.5 gap-y-1 text-xs text-ink2">
    <a href={buddyHash(location)} className="min-w-0 wrap-anywhere underline decoration-line2 underline-offset-4 hover:text-foreground transition-colors duration-150 motion-reduce:transition-none focus-visible:outline-2 focus-visible:outline-ring"
      onClick={open}>{group.name}</a>
    <QuotaUsage group={group} className="w-10" />
    {group.members.length > 1 && <span>{t("quota.shared", { n: formatNumber(group.members.length) })}</span>}
    {cooling && <CoolingTime until={group.coolingUntil!} />}
  </div>;
}
