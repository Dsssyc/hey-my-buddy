import { useId, type DragEvent, type HTMLAttributes } from "react";
import { cn } from "cn";
import { GripVertical } from "lucide-react";
import { useTranslation } from "react-i18next";
import { Hint } from "@/components/hint";
import { Button } from "@/components/ui/button";
import { StateMark } from "@/components/ui/state-mark";
import { ScrollArea } from "@/components/ui/scroll-area";
import { harnessName } from "../buddy-display";
import { modelServiceKey } from "../console-data";
import { formatNumber } from "../i18n/format";
import type { QuotaGroup, QuotaMember } from "../types";
import { CoolingTime, QuotaUsage } from "./QuotaUsage";

export type QuotaDrag = { group: QuotaGroup; member: QuotaMember };

export function quotaGroupElementId(groupId: string) {
  return `quota-group-${groupId}`;
}

export function QuotaGroupPanel({ group, cooling, localNodeId, disabled, highlighted, targeted, dropEvents,
  showProvider, onEdit, onClear, onDelete, onMove, onDragStart, onDragEnd }: {
  group: QuotaGroup; cooling: boolean; localNodeId: string | undefined; disabled: boolean;
  highlighted: boolean; targeted: boolean; dropEvents: HTMLAttributes<HTMLElement>;
  showProvider: (member: QuotaMember) => boolean;
  onEdit: (trigger: HTMLButtonElement) => void; onClear: () => void; onDelete: () => void;
  onMove: (member: QuotaMember, trigger: HTMLButtonElement) => void;
  onDragStart: (event: DragEvent, member: QuotaMember) => void; onDragEnd: () => void;
}) {
  const { t } = useTranslation(["buddies", "settings"]);
  const headingId = useId();
  const canDelete = !disabled && !group.members.length;
  return <section {...dropEvents} id={quotaGroupElementId(group.groupId)} tabIndex={-1} aria-labelledby={headingId}
    data-slot="quota-group" data-group-id={group.groupId} data-drop-active={highlighted || undefined}
    className={cn("min-w-0 rounded-(--radius-card) border bg-card outline-none focus-visible:ring-2 focus-visible:ring-ring",
      targeted && "border-line2", highlighted && "border-live bg-live/8")}>
    <header className="space-y-2 p-3 sm:px-4">
      <div className="flex flex-wrap items-start gap-x-3 gap-y-2">
        <h2 id={headingId} className="min-w-24 flex-1 wrap-anywhere text-base font-semibold">{group.name}</h2>
        <div className="flex flex-wrap gap-1">
          <Button variant="ghost" size="sm" disabled={disabled} onClick={event => onEdit(event.currentTarget)}>{t("quota.edit")}</Button>
          <Hint text={group.members.length ? t("quota.deleteBlocked") : undefined}>
            <Button variant="ghost" size="sm" aria-disabled={!canDelete || undefined}
              onClick={() => { if (canDelete) onDelete(); }}>{t("quota.delete")}</Button>
          </Hint>
        </div>
      </div>
      <QuotaUsage group={group} className="flex-1" />
      {cooling && <div className="flex flex-wrap items-center justify-between gap-2 text-xs">
        <CoolingTime until={group.coolingUntil!} />
        <Button variant="outline" size="sm" disabled={disabled} onClick={onClear}>{t("quota.clearCooling")}</Button>
      </div>}
    </header>
    {group.members.length > 0 ? <ScrollArea type="always" className="max-h-80 border-t"
      viewportProps={{ className: "max-h-80 [&>div]:block!" }}>
      <ul className="divide-y pr-2">
        {group.members.map(member => {
          const { nodeId, nodeAlias, model, harness, provider, enabledEffortCount } = member;
          const isLocal = nodeId === localNodeId;
          return <li key={modelServiceKey(member)} data-slot="quota-member" data-member-node={nodeId}
            draggable={!disabled} onDragStart={event => onDragStart(event, member)} onDragEnd={onDragEnd}
            className={cn("flex min-w-0 items-center gap-2 py-2 pr-1 pl-3 sm:pl-4", !disabled && "cursor-grab select-none active:cursor-grabbing")}>
            <GripVertical size={14} aria-hidden="true" className="shrink-0 text-ink3" />
            <div className="min-w-0 flex-1">
              <div className="wrap-anywhere text-sm font-medium">{model}</div>
              <div className="flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-ink2">
                <span data-slot="quota-node-badge" className={cn("max-w-full border-l pl-1.5 wrap-anywhere", isLocal ? "border-line2" : "border-live text-live")}>
                  {nodeAlias}<span className="sr-only"> · {t(isLocal ? "settings:nodes.local" : "settings:nodes.remote")}</span>
                </span>
                <span>{harnessName(harness)}</span>
                {showProvider(member) && <span className="wrap-anywhere">{provider}</span>}
                <span className="inline-flex items-center gap-1.5">
                  <StateMark kind={enabledEffortCount ? "live" : "idle"} />
                  {t("quota.enabled", { n: formatNumber(enabledEffortCount) })}
                </span>
              </div>
            </div>
            <Button variant="ghost" size="sm" disabled={disabled} onClick={event => onMove(member, event.currentTarget)}>
              {t("quota.move")}
            </Button>
          </li>;
        })}
      </ul>
    </ScrollArea> : <p className="border-t px-3 py-2 text-xs text-ink3 sm:px-4">{t("quota.noMembers")}</p>}
  </section>;
}
