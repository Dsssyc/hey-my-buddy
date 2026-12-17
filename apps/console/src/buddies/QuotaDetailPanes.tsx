import { useId, type DragEvent } from "react";
import { cn } from "cn";
import { ArrowRight, GripVertical, Merge, Plus, Split } from "lucide-react";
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
import { quotaGroupElementId, type ModelArchive } from "./quota-archives";

export type QuotaDrag = { group: QuotaGroup; member: QuotaMember };

export function ArchiveDetailPane({
  archive,
  cooling,
  localNodeId,
  nodesById,
  disabled,
  onMergeAll,
  onOpenGroup,
  onEditGroup,
  onClearCooling,
  onSplitMember,
  onMoveMember,
}: {
  archive: ModelArchive;
  cooling: Set<string>;
  localNodeId: string | undefined;
  nodesById: Map<string, ExecutionNode>;
  disabled: boolean;
  onMergeAll: () => void;
  onOpenGroup: (groupId: string) => void;
  onEditGroup: (group: QuotaGroup, trigger: HTMLButtonElement) => void;
  onClearCooling: (groupId: string) => void;
  onSplitMember: (member: QuotaMember) => void;
  onMoveMember: (group: QuotaGroup, member: QuotaMember, trigger: HTMLButtonElement) => void;
}) {
  const { t } = useTranslation(["buddies", "settings"]);
  const headingId = useId();

  return <section aria-labelledby={headingId} data-slot="quota-archive-detail" className="min-w-0">
    <header className="space-y-3 border-b pb-5">
      <div className="flex flex-wrap items-center gap-2 text-xs text-ink2">
        <HarnessLogo harness={archive.harness} />
        <span className="font-medium text-foreground">{harnessName(archive.harness)}</span>
        <span className="text-ink3" aria-hidden="true">·</span>
        <span className="text-ink3 wrap-anywhere">{archive.provider}</span>
      </div>
      <div className="flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0 flex-1 space-y-1.5">
          <h2 id={headingId} className="text-lg font-semibold text-foreground wrap-anywhere">{archive.model}</h2>
          <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-ink2">
            <span className="tabular-nums">
              {archive.instances.length === 1
                ? t("quota.archive.instanceSummaryOne")
                : t("quota.archive.instanceSummary", { n: formatNumber(archive.instances.length) })}
            </span>
            <span className="text-ink3" aria-hidden="true">·</span>
            {archive.isSplit ? <span className="inline-flex items-center gap-1.5 text-hand">
              <StateMark kind="hand" />
              {t("quota.archive.splitStatus", { n: formatNumber(archive.groups.length) })}
            </span> : <span className="inline-flex items-center gap-1.5">
              <StateMark kind={archive.cooling ? "hand" : archive.enabledTotal > 0 ? "live" : "idle"} />
              <span>{t(archive.isMultiNode || archive.isShared ? "quota.archive.unifiedStatus" : "quota.archive.singleStatus")}</span>
              <button type="button" onClick={() => onOpenGroup(archive.groups[0].groupId)}
                className="font-medium text-foreground underline decoration-line2 underline-offset-4 transition-colors duration-150 hover:text-live focus-visible:outline-2 focus-visible:outline-ring motion-reduce:transition-none">
                {archive.groups[0].name}
              </button>
            </span>}
          </div>
        </div>
        {archive.isSplit && <Button variant="outline" size="sm" disabled={disabled} onClick={onMergeAll}>
          <Merge size={14} aria-hidden="true" />
          {t("quota.archive.mergeAll")}
        </Button>}
      </div>
    </header>

    <div className="mt-6 space-y-2.5">
      <h3 className="text-xs font-medium text-ink2">{t("quota.archive.instancesHeading")}</h3>
      <ul className="divide-y border bg-card">
        {archive.instances.map(({ member, group }) => {
          const isLocal = member.nodeId === localNodeId;
          const node = nodesById.get(member.nodeId);
          const aliased = node !== undefined && node.userAlias !== null && node.userAlias !== node.nodeName;
          const isCooling = cooling.has(group.groupId);
          return <li key={modelServiceKey(member)} data-slot="archive-instance" data-member-node={member.nodeId}
            className="flex flex-wrap items-center gap-x-3 gap-y-2 px-4 py-3">
            <div className="min-w-0 flex-1 space-y-1">
              <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5 text-sm">
                <span data-slot="quota-node-badge"
                  className={cn("border-l-2 pl-2 font-medium wrap-anywhere", isLocal ? "border-line2 text-foreground" : "border-live text-live")}>
                  {member.nodeAlias}
                </span>
                <span className="text-xs text-ink3">
                  {t(isLocal ? "settings:nodes.local" : "settings:nodes.remote")}
                </span>
                {aliased && <span className="text-xs text-ink3">({node.nodeName})</span>}
                <span className="inline-flex items-center gap-1.5 text-xs text-ink2">
                  <StateMark kind={member.enabledEffortCount ? "live" : "idle"} />
                  {t("quota.enabled", { n: formatNumber(member.enabledEffortCount) })}
                </span>
              </div>
              <div className="flex flex-wrap items-center gap-x-2.5 gap-y-1 pl-2.5 text-xs text-ink2">
                <button type="button" onClick={() => onOpenGroup(group.groupId)}
                  className="min-w-0 truncate underline decoration-line2 underline-offset-4 transition-colors duration-150 hover:text-foreground focus-visible:outline-2 focus-visible:outline-ring motion-reduce:transition-none">
                  {group.name}
                </button>
                <span className="text-ink3 tabular-nums">{formatNumber(group.active)} / {formatNumber(group.effectiveLimit)}</span>
                {isCooling && <CoolingTime until={group.coolingUntil!} />}
              </div>
            </div>
            <div className="flex shrink-0 items-center gap-1">
              {group.members.length > 1 && <Button variant="ghost" size="sm" disabled={disabled}
                onClick={() => onSplitMember(member)}>
                <Split size={13} aria-hidden="true" />
                {t("quota.split")}
              </Button>}
              <Button variant="ghost" size="sm" disabled={disabled}
                onClick={event => onMoveMember(group, member, event.currentTarget)}>
                {t("quota.move")}
              </Button>
            </div>
          </li>;
        })}
      </ul>
    </div>

    <div className="mt-6 space-y-2.5">
      <h3 className="text-xs font-medium text-ink2">{t("quota.archive.governingHeading")}</h3>
      <ul className="divide-y border bg-card">
        {archive.groups.map(group => {
          const isCooling = cooling.has(group.groupId);
          const extraMembers = group.members.length - archive.instances.filter(item => item.group.groupId === group.groupId).length;
          return <li key={group.groupId} className="space-y-2.5 px-4 py-3.5">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div className="min-w-0 flex-1">
                <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5">
                  <span className="text-sm font-medium text-foreground wrap-anywhere">{group.name}</span>
                  {extraMembers > 0 && <span className="text-xs text-ink3">
                    {extraMembers === 1
                      ? t("quota.archive.extraModelsOne")
                      : t("quota.archive.extraModels", { n: formatNumber(extraMembers) })}
                  </span>}
                </div>
              </div>
              <div className="flex shrink-0 items-center gap-1.5">
                <Button variant="ghost" size="sm" disabled={disabled}
                  onClick={event => onEditGroup(group, event.currentTarget)}>{t("quota.edit")}</Button>
                <Button variant="outline" size="sm" onClick={() => onOpenGroup(group.groupId)}>
                  {t("quota.archive.openGroup")}
                  <ArrowRight size={13} aria-hidden="true" />
                </Button>
              </div>
            </div>
            <QuotaUsage group={group} className="flex-1" />
            {isCooling && <div className="flex flex-wrap items-center justify-between gap-2 border-l-2 border-hand-mark bg-hand-wash px-3 py-2 text-xs">
              <CoolingTime until={group.coolingUntil!} />
              <Button variant="outline" size="sm" disabled={disabled} onClick={() => onClearCooling(group.groupId)}>
                {t("quota.clearCooling")}
              </Button>
            </div>}
          </li>;
        })}
      </ul>
    </div>
  </section>;
}

export function GroupDetailPane({
  group,
  cooling,
  localNodeId,
  hasAddableMembers,
  disabled,
  showProvider,
  onEdit,
  onClear,
  onDelete,
  onAddMembers,
  onSplit,
  onMove,
  onDragStart,
  onDragEnd,
}: {
  group: QuotaGroup;
  cooling: boolean;
  localNodeId: string | undefined;
  hasAddableMembers: boolean;
  disabled: boolean;
  showProvider: (member: QuotaMember) => boolean;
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
  const canDelete = !disabled && !group.members.length;

  return <section id={quotaGroupElementId(group.groupId)} tabIndex={-1} aria-labelledby={headingId}
    data-slot="quota-group" data-group-id={group.groupId}
    className="min-w-0 outline-none focus-visible:ring-2 focus-visible:ring-ring">
    <header className="space-y-3 border-b pb-5">
      <div className="flex flex-wrap items-start justify-between gap-3">
        <h2 id={headingId} className="min-w-0 flex-1 text-lg font-semibold text-foreground wrap-anywhere">{group.name}</h2>
        <div className="flex shrink-0 flex-wrap items-center gap-1.5">
          <Button variant="outline" size="sm" disabled={disabled} onClick={event => onEdit(event.currentTarget)}>{t("quota.edit")}</Button>
          <Hint text={group.members.length ? t("quota.deleteBlocked") : undefined}>
            <Button variant="ghost" size="sm" aria-disabled={!canDelete || undefined}
              className={canDelete ? "text-fail transition-colors duration-150 hover:text-fail motion-reduce:transition-none" : undefined}
              onClick={() => { if (canDelete) onDelete(); }}>{t("quota.delete")}</Button>
          </Hint>
        </div>
      </div>
      <QuotaUsage group={group} className="h-2 flex-1" />
      {cooling && <div className="flex flex-wrap items-center justify-between gap-2 border-l-2 border-hand-mark bg-hand-wash px-3 py-2 text-xs">
        <CoolingTime until={group.coolingUntil!} />
        <Button variant="outline" size="sm" disabled={disabled} onClick={onClear}>{t("quota.clearCooling")}</Button>
      </div>}
    </header>

    <div className="mt-6 space-y-2.5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="text-xs font-medium text-ink2">
          {t("quota.group.membersHeading", { n: formatNumber(group.members.length) })}
        </h3>
        <Button variant="outline" size="sm" disabled={disabled || !hasAddableMembers}
          onClick={event => onAddMembers(event.currentTarget)}>
          <Plus size={14} aria-hidden="true" />
          {t("quota.group.addMembers")}
        </Button>
      </div>

      {group.members.length > 0 ? <ul className="divide-y border-y bg-card">
        {group.members.map(member => {
          const { nodeId, nodeAlias, model, harness, provider, enabledEffortCount } = member;
          const isLocal = nodeId === localNodeId;
          return <li key={modelServiceKey(member)} data-slot="quota-member" data-member-node={nodeId}
            draggable={!disabled} onDragStart={event => onDragStart(event, member)} onDragEnd={onDragEnd}
            className={cn("flex min-w-0 items-center gap-2.5 px-3 py-2.5 sm:px-4",
              !disabled && "cursor-grab select-none active:cursor-grabbing")}>
            <GripVertical size={14} aria-hidden="true" className="shrink-0 text-ink3" />
            <HarnessLogo harness={harness} />
            <div className="min-w-0 flex-1">
              <div className="text-sm font-medium text-foreground wrap-anywhere">{model}</div>
              <div className="mt-0.5 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-xs text-ink2">
                <span data-slot="quota-node-badge"
                  className={cn("max-w-full border-l-2 pl-1.5 wrap-anywhere", isLocal ? "border-line2" : "border-live text-live")}>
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
            <div className="flex shrink-0 items-center gap-1">
              {group.members.length > 1 && <Button variant="ghost" size="sm" disabled={disabled}
                onClick={() => onSplit(member)}>
                <Split size={13} aria-hidden="true" />
                {t("quota.split")}
              </Button>}
              <Button variant="ghost" size="sm" disabled={disabled}
                onClick={event => onMove(member, event.currentTarget)}>
                {t("quota.move")}
              </Button>
            </div>
          </li>;
        })}
      </ul> : <div className="space-y-2 border bg-card px-4 py-8 text-center">
        <p className="text-xs text-ink3">{t("quota.noMembers")}</p>
        {hasAddableMembers && <Button variant="outline" size="sm" disabled={disabled}
          onClick={event => onAddMembers(event.currentTarget)}>
          <Plus size={14} aria-hidden="true" />
          {t("quota.group.addMembers")}
        </Button>}
      </div>}
    </div>
  </section>;
}
