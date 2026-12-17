import { useId, type DragEvent } from "react";
import { cn } from "cn";
import { GripVertical, Plus, Split } from "lucide-react";
import { useTranslation } from "react-i18next";
import { Hint } from "@/components/hint";
import { Button } from "@/components/ui/button";
import { StateMark } from "@/components/ui/state-mark";
import { harnessName } from "../buddy-display";
import { modelServiceKey } from "../console-data";
import { formatNumber } from "../i18n/format";
import type { ExecutionNode, QuotaGroup, QuotaMember } from "../types";
import { HarnessLogo } from "./HarnessLogo";
import { CoolingTime, QuotaUsage } from "./QuotaUsage";
import { quotaGroupElementId, type QuotaGroupSummary } from "./quota-model";

export type QuotaDrag = { group: QuotaGroup; member: QuotaMember };

export function GroupDetailPane({
  summary,
  localNodeId,
  nodesById,
  showDisabled,
  hasAddableMembers,
  disabled,
  showProvider,
  onShowDisabled,
  onEdit,
  onClear,
  onDelete,
  onAddMembers,
  onSplit,
  onMove,
  onDragStart,
  onDragEnd,
}: {
  summary: QuotaGroupSummary;
  localNodeId: string | undefined;
  nodesById: Map<string, ExecutionNode>;
  showDisabled: boolean;
  hasAddableMembers: boolean;
  disabled: boolean;
  showProvider: (member: QuotaMember) => boolean;
  onShowDisabled: () => void;
  onEdit: (trigger: HTMLButtonElement) => void;
  onClear: () => void;
  onDelete: () => void;
  onAddMembers: (trigger: HTMLButtonElement) => void;
  onSplit: (member: QuotaMember) => void;
  onMove: (member: QuotaMember, trigger: HTMLButtonElement) => void;
  onDragStart: (event: DragEvent, member: QuotaMember) => void;
  onDragEnd: () => void;
}) {
  const { t } = useTranslation(["buddies", "settings"]);
  const headingId = useId();
  const { group, title, eyebrow, harnesses, isCooling, isCrossHarness } = summary;
  const canDelete = !disabled && !group.members.length;
  const sortedMembers = [...group.members].sort((a, b) => {
    const aEnabled = Number(a.enabledEffortCount > 0);
    const bEnabled = Number(b.enabledEffortCount > 0);
    if (bEnabled !== aEnabled) return bEnabled - aEnabled;
    const aLocal = Number(a.nodeId === localNodeId);
    const bLocal = Number(b.nodeId === localNodeId);
    if (bLocal !== aLocal) return bLocal - aLocal;
    const byModel = a.model.localeCompare(b.model);
    if (byModel !== 0) return byModel;
    return a.nodeAlias.localeCompare(b.nodeAlias);
  });
  const visibleMembers = showDisabled ? sortedMembers : sortedMembers.filter(member => member.enabledEffortCount > 0);
  const hiddenDisabled = showDisabled ? [] : sortedMembers.filter(member => member.enabledEffortCount === 0);
  const hiddenNodes = [...new Set(hiddenDisabled.map(member => member.nodeAlias))].join(" · ");
  const distinctProviders = new Set(group.members.map(member => member.provider)).size;

  return <section id={quotaGroupElementId(group.groupId)} tabIndex={-1} aria-labelledby={headingId}
    data-slot="quota-group" data-group-id={group.groupId}
    className="min-w-0 outline-none focus-visible:ring-2 focus-visible:ring-ring">
    <header className="space-y-3 border-b pb-5">
      {eyebrow ? <div className="flex flex-wrap items-center gap-2 text-xs text-ink2">
        <HarnessLogo harness={eyebrow.harness} className="size-4" />
        <span className="font-medium text-foreground">{harnessName(eyebrow.harness)}</span>
        <span className="text-ink3" aria-hidden="true">·</span>
        <span className="text-ink3 wrap-anywhere">{eyebrow.provider}</span>
      </div> : harnesses.length > 0 && <div className="flex flex-wrap items-center gap-2 text-xs text-ink2">
        <span className="inline-flex items-center gap-1.5">
          {harnesses.map(harness => <HarnessLogo key={harness} harness={harness} className="size-4" />)}
        </span>
        <span>{harnesses.map(harness => harnessName(harness)).join(" · ")}</span>
        {isCrossHarness && <span className="text-live font-medium">
          {t("quota.badges.crossHarness", { n: formatNumber(group.members.length) })}
        </span>}
      </div>}
      <div className="flex flex-wrap items-start justify-between gap-3">
        <h2 id={headingId} className="min-w-0 flex-1 text-lg font-semibold text-foreground wrap-anywhere">{title}</h2>
        <div className="flex shrink-0 flex-wrap items-center gap-1.5">
          <Button type="button" variant="outline" size="sm" disabled={disabled} onClick={event => onEdit(event.currentTarget)}>{t("quota.edit")}</Button>
          <Hint text={group.members.length ? t("quota.deleteBlocked") : undefined}>
            <Button type="button" variant="ghost" size="sm" aria-disabled={!canDelete || undefined}
              className={canDelete ? "text-fail transition-colors duration-150 hover:text-fail motion-reduce:transition-none" : undefined}
              onClick={() => { if (canDelete) onDelete(); }}>{t("quota.delete")}</Button>
          </Hint>
        </div>
      </div>
      <QuotaUsage group={group} className="h-2 flex-1" />
      {isCooling && <div className="flex flex-wrap items-center justify-between gap-2 border-l-2 border-hand-mark bg-hand-wash px-3 py-2 text-xs">
        <CoolingTime until={group.coolingUntil!} />
        <Button type="button" variant="outline" size="sm" disabled={disabled} onClick={onClear}>{t("quota.clearCooling")}</Button>
      </div>}
    </header>

    <div className="mt-6 space-y-2.5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="text-xs font-medium text-ink2">
          {t("quota.group.membersHeading", { n: formatNumber(group.members.length) })}
        </h3>
        <Button type="button" variant="outline" size="sm" disabled={disabled || !hasAddableMembers}
          onClick={event => onAddMembers(event.currentTarget)}>
          <Plus size={14} aria-hidden="true" />
          {t("quota.group.addMembers")}
        </Button>
      </div>

      {group.members.length > 0 ? <div className="border bg-card">
        {visibleMembers.length > 0 && <ul className="divide-y">
          {visibleMembers.map(member => {
            const { nodeId, nodeAlias, model, harness, provider, enabledEffortCount } = member;
            const isLocal = nodeId === localNodeId;
            const node = nodesById.get(nodeId);
            const aliased = node !== undefined && node.userAlias !== null && node.userAlias !== node.nodeName;
            const displayProvider = showProvider(member) || distinctProviders > 1 || isCrossHarness;
            return <li key={modelServiceKey(member)} data-slot="quota-member" data-member-node={nodeId}
              draggable={!disabled} onDragStart={event => onDragStart(event, member)} onDragEnd={onDragEnd}
              className={cn("flex min-w-0 items-center gap-2.5 px-3 py-2.5 sm:px-4",
                !disabled && "cursor-grab active:cursor-grabbing",
                enabledEffortCount === 0 && "opacity-75")}>
              <GripVertical size={14} aria-hidden="true" className="shrink-0 text-ink3" />
              <HarnessLogo harness={harness} className="size-4" />
              <div className="min-w-0 flex-1 space-y-0.5">
                <div className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5 text-sm">
                  <span className="font-medium text-foreground wrap-anywhere">{model}</span>
                  {(isCrossHarness || !eyebrow) && <span className="text-xs text-ink2">{harnessName(harness)}</span>}
                  {displayProvider && <span className="text-xs text-ink3 wrap-anywhere">{provider}</span>}
                </div>
                <div className="flex flex-wrap items-center gap-x-2.5 gap-y-0.5 text-xs text-ink2">
                  <span data-slot="quota-node-badge"
                    className={cn("border-l-2 pl-2 font-medium wrap-anywhere", isLocal ? "border-line2 text-foreground" : "border-live text-live")}>
                    {nodeAlias}
                  </span>
                  {aliased && <span className="text-ink3">({node.nodeName})</span>}
                  <span className="inline-flex items-center gap-1.5">
                    <StateMark kind={enabledEffortCount ? "live" : "idle"} />
                    {enabledEffortCount > 0 ? t("quota.enabled", { n: formatNumber(enabledEffortCount) }) : t("quota.disabledMember")}
                  </span>
                </div>
              </div>
              <div className="flex shrink-0 items-center gap-1">
                {group.members.length > 1 && <Button type="button" variant="ghost" size="sm" disabled={disabled}
                  onClick={() => onSplit(member)}>
                  <Split size={13} aria-hidden="true" />
                  {t("quota.split")}
                </Button>}
                <Button type="button" variant="ghost" size="sm" disabled={disabled}
                  onClick={event => onMove(member, event.currentTarget)}>
                  {t("quota.move")}
                </Button>
              </div>
            </li>;
          })}
        </ul>}
        {hiddenDisabled.length > 0 && <div data-slot="quota-hidden-members"
          className={cn("flex flex-wrap items-center justify-between gap-2 px-4 py-2.5 text-xs text-ink3", visibleMembers.length > 0 && "border-t")}>
          <span>
            {hiddenDisabled.length === 1
              ? t("quota.group.hiddenDisabledOne", { nodes: hiddenNodes })
              : t("quota.group.hiddenDisabled", { n: formatNumber(hiddenDisabled.length), nodes: hiddenNodes })}
          </span>
          <Button type="button" variant="ghost" size="sm" onClick={onShowDisabled}>{t("quota.showDisabled")}</Button>
        </div>}
      </div> : <p className="border bg-card px-4 py-6 text-center text-sm text-ink3">{t("quota.noMembers")}</p>}
    </div>
  </section>;
}
