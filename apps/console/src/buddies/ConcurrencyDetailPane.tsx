import { useEffect, useId, useMemo, useState, type DragEvent } from "react";
import { cn } from "cn";
import { ChevronDown, GripVertical, Plus, Split } from "lucide-react";
import { useTranslation } from "react-i18next";
import { Hint } from "@/components/hint";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Segmented, SegmentedItem } from "@/components/ui/segmented";
import { modelServiceKey } from "../console-data";
import { formatNumber } from "../i18n/format";
import type { ConcurrencyGroup, ExecutionNode, GroupMember } from "../types";
import { GroupHarnessEyebrow } from "./HarnessSlot";
import { InlineGroupName, InlineGroupLimit } from "./InlineGroupFields";
import { LimitMemberCells, LimitMemberList, memberRowClass } from "./LimitMemberCells";
import { HarnessLogo } from "./HarnessLogo";
import { ConcurrencySlots } from "./LimitUsage";
import {
  bucketMembers,
  concurrencyGroupElementId,
  sortMembers,
  type ConcurrencyGroupSummary,
  type MemberGrouping,
} from "./limit-model";

export type ConcurrencyDrag = { group: ConcurrencyGroup; member: GroupMember };

export function ConcurrencyDetailPane({
  summary,
  localNodeId,
  nodesById,
  showDisabled,
  hasAddableMembers,
  disabled,
  showProvider,
  onShowDisabled,
  onRename,
  onLimitChange,
  onDelete,
  onAddMembers,
  onSplit,
  onMove,
  onDragStart,
  onDragEnd,
}: {
  summary: ConcurrencyGroupSummary;
  localNodeId: string | undefined;
  nodesById: ReadonlyMap<string, ExecutionNode>;
  showDisabled: boolean;
  hasAddableMembers: boolean;
  disabled: boolean;
  showProvider: (member: GroupMember) => boolean;
  onShowDisabled: () => void;
  onRename: (name: string) => void;
  onLimitChange: (limit: number) => void;
  onDelete: () => void;
  onAddMembers: (trigger: HTMLButtonElement) => void;
  onSplit: (members: GroupMember[]) => void;
  onMove: (members: GroupMember[], trigger: HTMLButtonElement) => void;
  onDragStart: (event: DragEvent, member: GroupMember) => void;
  onDragEnd: () => void;
}) {
  const { t } = useTranslation("buddies");
  const headingId = useId();
  const { group, title, eyebrow, harnesses, isCrossHarness } = summary;
  const canDelete = !disabled && !group.members.length;

  const sortedMembers = useMemo(() => sortMembers(group.members, localNodeId), [group.members, localNodeId]);
  const visibleMembers = showDisabled ? sortedMembers : sortedMembers.filter(member => member.enabledEffortCount > 0);
  const hiddenDisabled = showDisabled ? [] : sortedMembers.filter(member => member.enabledEffortCount === 0);
  const hiddenNodes = [...new Set(hiddenDisabled.map(member => member.nodeAlias))].join(" · ");
  const distinctProviders = new Set(group.members.map(member => member.provider)).size;
  const distinctNodes = new Set(visibleMembers.map(member => member.nodeId)).size;
  const distinctHarnesses = new Set(visibleMembers.map(member => member.harness)).size;
  const showGroupingToggle = visibleMembers.length > 4 || distinctNodes > 1 || distinctHarnesses > 1;

  const [grouping, setGrouping] = useState<MemberGrouping>("flat");
  const [collapsed, setCollapsed] = useState<Record<string, boolean>>({});
  const [batchMode, setBatchMode] = useState(false);
  const [selectedKeys, setSelectedKeys] = useState<Set<string>>(() => new Set());

  const effectiveGrouping: MemberGrouping = showGroupingToggle ? grouping : "flat";
  const buckets = useMemo(
    () => bucketMembers(visibleMembers, effectiveGrouping, localNodeId),
    [effectiveGrouping, localNodeId, visibleMembers],
  );

  // Drop stale selected keys when snapshot updates.
  const visibleKeySet = useMemo(() => new Set(visibleMembers.map(modelServiceKey)), [visibleMembers]);
  useEffect(() => {
    setSelectedKeys(previous => {
      if (previous.size === 0) return previous;
      const pruned = new Set([...previous].filter(key => visibleKeySet.has(key)));
      return pruned.size === previous.size ? previous : pruned;
    });
  }, [visibleKeySet]);

  const selectedMembers = visibleMembers.filter(member => selectedKeys.has(modelServiceKey(member)));

  function toggleOne(key: string) {
    setSelectedKeys(previous => {
      const next = new Set(previous);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  }

  function toggleBucket(keys: string[], selectAll: boolean) {
    setSelectedKeys(previous => {
      const next = new Set(previous);
      for (const key of keys) {
        if (selectAll) next.add(key);
        else next.delete(key);
      }
      return next;
    });
  }

  function renderMemberRow(member: GroupMember) {
    const key = modelServiceKey(member);
    const { nodeId, nodeAlias, model, enabledEffortCount } = member;
    const displayProvider = showProvider(member) || distinctProviders > 1 || isCrossHarness;
    const checked = selectedKeys.has(key);
    const checkbox = <Checkbox checked={checked} disabled={disabled} aria-label={`${model} · ${nodeAlias}`}
      onCheckedChange={() => toggleOne(key)} />;

    return <li key={key} data-slot="concurrency-member" data-member-node={nodeId}
      draggable={!disabled && !batchMode}
      onDragStart={event => onDragStart(event, member)}
      onDragEnd={onDragEnd}
      className={cn(memberRowClass,
        batchMode ? "[--member-actions:0px]" : "[--member-actions:8rem]",
        !disabled && !batchMode && "cursor-grab active:cursor-grabbing",
        checked && "bg-selected-row",
        enabledEffortCount === 0 && "opacity-75",
      )}>
      <LimitMemberCells member={member} node={nodesById.get(nodeId)} local={nodeId === localNodeId} provider={displayProvider}
        control={batchMode ? checkbox : <GripVertical size={14} aria-hidden="true" className="text-ink3" />}
        actions={!batchMode && <>
          {group.members.length > 1 && <Button type="button" variant="ghost" size="sm" disabled={disabled}
            onClick={() => onSplit([member])}>
            <Split size={13} aria-hidden="true" />
            {t("limits.concurrency.split")}
          </Button>}
          <Button type="button" variant="ghost" size="sm" disabled={disabled}
            onClick={event => onMove([member], event.currentTarget)}>
            {t("limits.concurrency.move")}
          </Button>
        </>} />
    </li>;
  }

  return <section id={concurrencyGroupElementId(group.groupId)} tabIndex={-1} aria-labelledby={headingId}
    data-slot="concurrency-group" data-group-id={group.groupId}
    className="@container min-w-0 outline-none focus-visible:ring-2 focus-visible:ring-ring">
    <header className="space-y-3 border-b pb-5">
      <GroupHarnessEyebrow harnesses={harnesses} members={group.members} provider={eyebrow?.provider} />
      <div className="flex flex-wrap items-start justify-between gap-2">
        <InlineGroupName headingId={headingId} title={title} kind="concurrency" disabled={disabled} onSave={onRename} />
        <div className="flex shrink-0 flex-wrap items-center gap-1.5">
          <Hint text={group.members.length ? t("limits.concurrency.deleteBlocked") : undefined}>
            <Button type="button" variant="ghost" size="sm" aria-disabled={!canDelete || undefined}
              className={canDelete ? "text-fail transition-colors duration-150 hover:text-fail motion-reduce:transition-none" : undefined}
              onClick={() => { if (canDelete) onDelete(); }}>
              {t("limits.concurrency.delete")}
            </Button>
          </Hint>
        </div>
      </div>
      <div className="flex flex-col items-start gap-3 @min-[620px]:flex-row">
        <div className="flex min-h-8 min-w-0 items-center gap-2">
          <span className="shrink-0 text-xs text-ink2">{t("limits.concurrency.currentOccupancy")}</span>
          <ConcurrencySlots group={group} />
        </div>
        <div className="min-w-0 @min-[620px]:shrink-0 @min-[620px]:border-l @min-[620px]:border-line @min-[620px]:pl-3">
          <InlineGroupLimit limit={group.effectiveLimit} disabled={disabled} onSave={onLimitChange} />
        </div>
      </div>
    </header>

    <div className="mt-6 space-y-2.5">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h3 className="text-xs font-medium text-ink2">
          {t("limits.concurrency.membersHeading", { n: formatNumber(group.members.length) })}
        </h3>
        <div className="flex flex-wrap items-center gap-2">
          {showGroupingToggle && <Segmented value={effectiveGrouping} aria-label={t("limits.grouping.label")}
            onValueChange={value => { if (value === "flat" || value === "node" || value === "harness") setGrouping(value); }}
            className="h-7 bg-card">
            <SegmentedItem value="flat" className="px-2 text-xs">{t("limits.grouping.flat")}</SegmentedItem>
            {distinctNodes > 1 && <SegmentedItem value="node" className="px-2 text-xs">{t("limits.grouping.node")}</SegmentedItem>}
            {(distinctHarnesses > 1 || distinctProviders > 1) && <SegmentedItem value="harness" className="px-2 text-xs">{t("limits.grouping.harness")}</SegmentedItem>}
          </Segmented>}
          {visibleMembers.length > 1 && <Button type="button" variant={batchMode ? "secondary" : "ghost"} size="sm" disabled={disabled}
            onClick={() => {
              setBatchMode(previous => !previous);
              setSelectedKeys(new Set());
            }}>
            {t(batchMode ? "limits.concurrency.batchDone" : "limits.concurrency.batchSelect")}
          </Button>}
          <Button type="button" variant="outline" size="sm" disabled={disabled || !hasAddableMembers}
            onClick={event => onAddMembers(event.currentTarget)}>
            <Plus size={14} aria-hidden="true" />
            {t("limits.concurrency.addMembers")}
          </Button>
        </div>
      </div>

      {batchMode && <div data-slot="concurrency-batch-bar" className="flex flex-wrap items-center justify-between gap-2 border-l-2 border-live bg-card px-3 py-2 text-xs">
        <span className="text-ink2 tabular-nums">{t("limits.concurrency.batchSelected", { n: formatNumber(selectedMembers.length) })}</span>
        <div className="flex items-center gap-1.5">
          {group.members.length > selectedMembers.length && <Button type="button" variant="outline" size="sm"
            disabled={disabled || selectedMembers.length === 0}
            onClick={() => {
              onSplit(selectedMembers);
              setSelectedKeys(new Set());
              setBatchMode(false);
            }}>
            <Split size={13} aria-hidden="true" />
            {t("limits.concurrency.batchSplit")}
          </Button>}
          <Button type="button" variant="outline" size="sm"
            disabled={disabled || selectedMembers.length === 0}
            onClick={event => onMove(selectedMembers, event.currentTarget)}>
            {t("limits.concurrency.batchMove")}
          </Button>
        </div>
      </div>}

      {group.members.length > 0 ? <LimitMemberList className={visibleMembers.length > 6 ? "[&_[data-slot=scroll-area-viewport]]:pr-2.5" : ""}>
        {visibleMembers.length > 0 && (effectiveGrouping === "flat"
          ? <ul className="divide-y">{visibleMembers.map(renderMemberRow)}</ul>
          : <div className="divide-y">
            {buckets.map(bucket => {
              const isCollapsed = !!collapsed[bucket.key];
              const bucketKeys = bucket.members.map(modelServiceKey);
              const checkedCount = bucketKeys.filter(key => selectedKeys.has(key)).length;
              const bucketChecked: boolean | "indeterminate" = checkedCount === 0
                ? false : checkedCount === bucketKeys.length ? true : "indeterminate";
              return <div key={bucket.key} data-slot="member-bucket">
                <div className="sticky top-0 z-10 flex items-center gap-2 bg-sunk px-3 py-2 text-xs sm:px-4">
                  {batchMode && <Checkbox checked={bucketChecked} disabled={disabled}
                    aria-label={t("limits.picker.selectBucket", { name: bucket.label })}
                    onCheckedChange={() => toggleBucket(bucketKeys, checkedCount < bucketKeys.length)} />}
                  <button type="button" aria-expanded={!isCollapsed}
                    onClick={() => setCollapsed(previous => ({ ...previous, [bucket.key]: !isCollapsed }))}
                    className="flex min-w-0 flex-1 items-center gap-2 text-left outline-none focus-visible:ring-2 focus-visible:ring-ring">
                    <ChevronDown size={13} aria-hidden="true" className={cn("shrink-0 text-ink3 transition-transform duration-150 motion-reduce:transition-none", isCollapsed && "-rotate-90")} />
                    {bucket.harness && <HarnessLogo harness={bucket.harness} className="size-3.5" />}
                    <span className={cn("min-w-0 flex-1 truncate font-medium", bucket.isRemoteNode ? "text-live" : "text-foreground")}>
                      {bucket.label}
                    </span>
                    <span className="shrink-0 text-ink3 tabular-nums">
                      {t("limits.grouping.bucketCount", { n: formatNumber(bucket.members.length) })}
                    </span>
                  </button>
                </div>
                {!isCollapsed && <ul className="divide-y border-t">{bucket.members.map(renderMemberRow)}</ul>}
              </div>;
            })}
          </div>)}
        {hiddenDisabled.length > 0 && <div data-slot="concurrency-hidden-members"
          className={cn("flex flex-wrap items-center justify-between gap-2 px-4 py-2.5 text-xs text-ink3", visibleMembers.length > 0 && "border-t")}>
          <span>
            {hiddenDisabled.length === 1
              ? t("limits.concurrency.hiddenDisabledOne", { nodes: hiddenNodes })
              : t("limits.concurrency.hiddenDisabled", { n: formatNumber(hiddenDisabled.length), nodes: hiddenNodes })}
          </span>
          <Button type="button" variant="ghost" size="sm" onClick={onShowDisabled}>{t("limits.showDisabled")}</Button>
        </div>}
      </LimitMemberList> : <p className="border bg-card px-4 py-6 text-center text-sm text-ink3">{t("limits.concurrency.noMembers")}</p>}
    </div>
  </section>;
}
