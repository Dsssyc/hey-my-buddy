import { useMemo, useState, type ReactNode } from "react";
import { cn } from "cn";
import { useTranslation } from "react-i18next";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { DialogDescription, DialogFooter, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { ScrollArea } from "@/components/ui/scroll-area";
import { Segmented, SegmentedItem } from "@/components/ui/segmented";
import { StateMark } from "@/components/ui/state-mark";
import { harnessName } from "../buddy-display";
import { modelServiceKey } from "../console-data";
import { formatNumber } from "../i18n/format";
import type { ExecutionNode, GroupMember } from "../types";
import { HarnessLogo } from "./HarnessLogo";
import { bucketMembers, compareHarnesses, sortMembers } from "./limit-model";

export type PickerCandidate = {
  key: string;
  member: GroupMember;
  currentLabel: string | null;
};

type PickerGroupBy = "harness" | "node";

const chipBase = "inline-flex h-6 items-center gap-1.5 border px-2 text-xs whitespace-nowrap transition-colors duration-150 outline-none focus-visible:ring-2 focus-visible:ring-ring motion-reduce:transition-none";

/**
 * High-cardinality multi-dimensional model service picker:
 * Node × Harness × Provider × keyword/family filter + tri-state bucket selection.
 */
export function MemberPicker({
  candidates,
  selected,
  onSelectedChange,
  localNodeId,
  nodesById,
  showProvider,
  disabled,
  heightClass = "h-72",
  autoFocusSearch = false,
}: {
  candidates: readonly PickerCandidate[];
  selected: ReadonlySet<string>;
  onSelectedChange: (next: Set<string>) => void;
  localNodeId: string | undefined;
  nodesById: ReadonlyMap<string, ExecutionNode>;
  showProvider: (member: GroupMember) => boolean;
  disabled: boolean;
  heightClass?: string;
  autoFocusSearch?: boolean;
}) {
  const { t } = useTranslation("buddies");
  const hasEnabled = candidates.some(item => item.member.enabledEffortCount > 0);
  const hasDisabled = candidates.some(item => item.member.enabledEffortCount === 0);
  const [showDisabled, setShowDisabled] = useState(!hasEnabled);
  const [query, setQuery] = useState("");
  const [selectedNodes, setSelectedNodes] = useState<Set<string>>(() => new Set());
  const [selectedHarnesses, setSelectedHarnesses] = useState<Set<string>>(() => new Set());
  const [selectedProviders, setSelectedProviders] = useState<Set<string>>(() => new Set());
  const [groupBy, setGroupBy] = useState<PickerGroupBy>("harness");

  const effectiveShowDisabled = !hasEnabled || showDisabled;

  const eligible = useMemo(() => {
    const pool = effectiveShowDisabled
      ? candidates
      : candidates.filter(item => item.member.enabledEffortCount > 0 || selected.has(item.key));
    const ordered = sortMembers(pool.map(item => item.member), localNodeId);
    const byKey = new Map(pool.map(item => [item.key, item]));
    return ordered.map(member => byKey.get(modelServiceKey(member))!);
  }, [candidates, effectiveShowDisabled, localNodeId, selected]);

  const facetNodes = useMemo(() => {
    const map = new Map<string, { nodeId: string; alias: string; isLocal: boolean }>();
    for (const { member } of eligible) {
      if (!map.has(member.nodeId)) {
        map.set(member.nodeId, { nodeId: member.nodeId, alias: member.nodeAlias, isLocal: member.nodeId === localNodeId });
      }
    }
    return [...map.values()].sort((a, b) => Number(b.isLocal) - Number(a.isLocal) || a.alias.localeCompare(b.alias));
  }, [eligible, localNodeId]);

  const facetHarnesses = useMemo(
    () => [...new Set(eligible.map(item => item.member.harness))].sort(compareHarnesses),
    [eligible],
  );

  const afterNodeHarness = useMemo(() => eligible.filter(({ member }) => (
    (selectedNodes.size === 0 || selectedNodes.has(member.nodeId))
    && (selectedHarnesses.size === 0 || selectedHarnesses.has(member.harness))
  )), [eligible, selectedHarnesses, selectedNodes]);

  const facetProviders = useMemo(
    () => [...new Set(afterNodeHarness.map(item => item.member.provider))].sort((a, b) => a.localeCompare(b)),
    [afterNodeHarness],
  );

  const visible = useMemo(() => {
    const needle = query.trim().toLowerCase();
    return afterNodeHarness.filter(({ member, currentLabel }) => {
      if (selectedProviders.size > 0 && !selectedProviders.has(member.provider)) return false;
      if (!needle) return true;
      const original = nodesById.get(member.nodeId)?.nodeName ?? "";
      return [
        member.model, member.harness, harnessName(member.harness), member.provider,
        member.nodeAlias, original, currentLabel ?? "",
      ].some(field => field.toLowerCase().includes(needle));
    });
  }, [afterNodeHarness, nodesById, query, selectedProviders]);

  const byKey = useMemo(() => new Map(visible.map(item => [item.key, item])), [visible]);
  const effectiveGroupBy: PickerGroupBy = facetNodes.length > 1 ? groupBy : "harness";
  const buckets = useMemo(
    () => bucketMembers(visible.map(item => item.member), effectiveGroupBy, localNodeId),
    [effectiveGroupBy, localNodeId, visible],
  );

  function toggleSet(set: Set<string>, value: string, apply: (next: Set<string>) => void) {
    const next = new Set(set);
    if (next.has(value)) next.delete(value);
    else next.add(value);
    apply(next);
  }

  function toggleItem(key: string) {
    const next = new Set(selected);
    if (next.has(key)) next.delete(key);
    else next.add(key);
    onSelectedChange(next);
  }

  function toggleKeys(keys: string[], selectAll: boolean) {
    const next = new Set(selected);
    for (const key of keys) {
      if (selectAll) next.add(key);
      else next.delete(key);
    }
    onSelectedChange(next);
  }

  const visibleKeys = visible.map(item => item.key);
  const allVisibleSelected = visibleKeys.length > 0 && visibleKeys.every(key => selected.has(key));
  const showFacets = facetNodes.length > 1 || facetHarnesses.length > 1 || facetProviders.length > 1;

  return <div data-slot="member-picker" className="space-y-2.5">
    <div className="flex flex-wrap items-center gap-2">
      <Input type="search" value={query} autoFocus={autoFocusSearch} onChange={event => setQuery(event.target.value)}
        aria-label={t("limits.picker.search")} placeholder={t("limits.picker.search")}
        className="h-8 min-w-44 flex-1 text-xs shadow-none" />
      {hasEnabled && hasDisabled && <label className="flex items-center gap-1.5 text-xs whitespace-nowrap text-ink2">
        <Checkbox checked={showDisabled} onCheckedChange={checked => setShowDisabled(checked === true)} />
        {t("limits.showDisabled")}
      </label>}
      {visibleKeys.length > 0 && <Button type="button" variant="outline" size="sm" className="h-8 px-2.5 text-xs"
        disabled={disabled} onClick={() => toggleKeys(visibleKeys, !allVisibleSelected)}>
        {allVisibleSelected
          ? t("limits.picker.clearFiltered")
          : t("limits.picker.selectFiltered", { n: formatNumber(visibleKeys.length) })}
      </Button>}
    </div>

    {showFacets && <div data-slot="picker-facets" className="flex flex-wrap items-center gap-x-3 gap-y-1.5 border-y py-2 text-xs">
      {facetNodes.length > 1 && <div role="group" aria-label={t("limits.picker.nodesLabel")} className="flex flex-wrap items-center gap-1">
        {facetNodes.map(node => {
          const active = selectedNodes.has(node.nodeId);
          return <button key={node.nodeId} type="button" aria-pressed={active}
            onClick={() => toggleSet(selectedNodes, node.nodeId, setSelectedNodes)}
            className={cn(chipBase,
              active
                ? (node.isLocal ? "border-foreground bg-selected-row text-foreground font-medium" : "border-live bg-live/12 text-live font-medium")
                : "border-line bg-card text-ink2 transition-colors duration-150 hover:border-line2 hover:text-foreground motion-reduce:transition-none")}>
            {node.alias}
          </button>;
        })}
      </div>}
      {facetHarnesses.length > 1 && <div role="group" aria-label={t("limits.picker.harnessesLabel")} className="flex flex-wrap items-center gap-1">
        {facetHarnesses.map(harness => {
          const active = selectedHarnesses.has(harness);
          return <button key={harness} type="button" aria-pressed={active}
            onClick={() => {
              toggleSet(selectedHarnesses, harness, setSelectedHarnesses);
              setSelectedProviders(new Set());
            }}
            className={cn(chipBase,
              active ? "border-foreground bg-selected-row text-foreground font-medium" : "border-line bg-card text-ink2 transition-colors duration-150 hover:border-line2 hover:text-foreground motion-reduce:transition-none")}>
            <HarnessLogo harness={harness} className="size-3.5" />
            <span>{harnessName(harness)}</span>
          </button>;
        })}
      </div>}
      {facetProviders.length > 1 && <div role="group" aria-label={t("limits.picker.providersLabel")} className="flex flex-wrap items-center gap-1">
        {facetProviders.map(provider => {
          const active = selectedProviders.has(provider);
          return <button key={provider} type="button" aria-pressed={active}
            onClick={() => toggleSet(selectedProviders, provider, setSelectedProviders)}
            className={cn(chipBase,
              active ? "border-foreground bg-selected-row text-foreground font-medium" : "border-line bg-card text-ink3 transition-colors duration-150 hover:border-line2 hover:text-foreground motion-reduce:transition-none")}>
            {provider}
          </button>;
        })}
      </div>}
      {facetNodes.length > 1 && <div className="ml-auto">
        <Segmented value={groupBy} aria-label={t("limits.grouping.label")}
          onValueChange={value => { if (value === "harness" || value === "node") setGroupBy(value); }}
          className="bg-card">
          <SegmentedItem value="harness" className="h-6 px-2 text-xs">{t("limits.grouping.harness")}</SegmentedItem>
          <SegmentedItem value="node" className="h-6 px-2 text-xs">{t("limits.grouping.node")}</SegmentedItem>
        </Segmented>
      </div>}
    </div>}

    <ScrollArea className={cn(heightClass, "border-y")} viewportProps={{ className: cn(heightClass, "[&>div]:block!") }}>
      {buckets.length > 0 ? <div className="divide-y">
        {buckets.map(bucket => {
          const bucketKeys = bucket.members.map(member => modelServiceKey(member));
          const checkedCount = bucketKeys.filter(key => selected.has(key)).length;
          const bucketChecked: boolean | "indeterminate" = checkedCount === 0
            ? false : checkedCount === bucketKeys.length ? true : "indeterminate";
          return <div key={bucket.key} data-slot="picker-bucket">
            <div className="sticky top-0 z-10 flex items-center gap-2 border-b bg-sunk px-2.5 py-1.5 text-xs">
              <Checkbox checked={bucketChecked} disabled={disabled}
                aria-label={t("limits.picker.selectBucket", { name: bucket.label })}
                onCheckedChange={() => toggleKeys(bucketKeys, checkedCount < bucketKeys.length)} />
              {bucket.harness && <HarnessLogo harness={bucket.harness} className="size-3.5" />}
              <span className={cn("min-w-0 flex-1 truncate font-medium",
                bucket.isRemoteNode ? "text-live" : "text-ink2")}>
                {bucket.label}
              </span>
              <span className="shrink-0 text-ink3 tabular-nums">
                {checkedCount > 0 ? `${formatNumber(checkedCount)} / ${formatNumber(bucketKeys.length)}` : formatNumber(bucketKeys.length)}
              </span>
            </div>
            <ul className="divide-y">
              {bucket.members.map(member => {
                const key = modelServiceKey(member);
                const candidate = byKey.get(key)!;
                const isLocal = member.nodeId === localNodeId;
                const isChecked = selected.has(key);
                return <li key={key}>
                  <label className={cn(
                    "flex cursor-pointer items-center gap-2.5 px-3 py-2 text-xs transition-colors duration-150 hover:bg-sunk motion-reduce:transition-none",
                    isChecked && "bg-selected-row",
                    member.enabledEffortCount === 0 && "opacity-75",
                  )}>
                    <Checkbox checked={isChecked} disabled={disabled} onCheckedChange={() => toggleItem(key)} />
                    <span className="min-w-0 flex-1">
                      <span className="block truncate font-medium text-foreground">{member.model}</span>
                      <span className="mt-0.5 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-xs text-ink2">
                        {effectiveGroupBy !== "node" && <span className={cn("border-l pl-1.5", isLocal ? "border-line2" : "border-live text-live")}>{member.nodeAlias}</span>}
                        {effectiveGroupBy === "node" && <span className="inline-flex items-center gap-1">
                          <HarnessLogo harness={member.harness} className="size-3.5" />
                          <span>{harnessName(member.harness)}</span>
                        </span>}
                        {effectiveGroupBy === "node" && showProvider(member) && <span className="text-ink3 wrap-anywhere">{member.provider}</span>}
                        <span className="inline-flex items-center gap-1">
                          <StateMark kind={member.enabledEffortCount ? "live" : "idle"} />
                          {member.enabledEffortCount > 0 ? t("limits.enabled", { n: formatNumber(member.enabledEffortCount) }) : t("limits.disabledMember")}
                        </span>
                      </span>
                    </span>
                    <span className="max-w-36 shrink-0 truncate text-xs text-ink3">
                      {candidate.currentLabel
                        ? t("limits.picker.currentGroup", { name: candidate.currentLabel })
                        : t("limits.picker.currentStandalone")}
                    </span>
                  </label>
                </li>;
              })}
            </ul>
          </div>;
        })}
      </div> : <p className="px-3 py-8 text-center text-xs text-ink3">
        {t(candidates.length ? "limits.picker.noMatches" : "limits.picker.empty")}
      </p>}
    </ScrollArea>
  </div>;
}

export function MemberPickerDialog({
  title,
  description,
  submitLabel,
  candidates,
  localNodeId,
  nodesById,
  showProvider,
  disabled,
  feedback,
  onSubmit,
  onClose,
}: {
  title: string;
  description: string;
  submitLabel: (count: number) => string;
  candidates: readonly PickerCandidate[];
  localNodeId: string | undefined;
  nodesById: ReadonlyMap<string, ExecutionNode>;
  showProvider: (member: GroupMember) => boolean;
  disabled: boolean;
  feedback: ReactNode;
  onSubmit: (members: GroupMember[]) => void;
  onClose: () => void;
}) {
  const { t } = useTranslation("buddies");
  const [selected, setSelected] = useState<Set<string>>(() => new Set());
  const chosenMembers = useMemo(
    () => candidates.filter(item => selected.has(item.key)).map(item => item.member),
    [candidates, selected],
  );

  return <>
    <DialogTitle>{title}</DialogTitle>
    <DialogDescription>{description}</DialogDescription>
    <MemberPicker candidates={candidates} selected={selected} onSelectedChange={setSelected}
      localNodeId={localNodeId} nodesById={nodesById} showProvider={showProvider} disabled={disabled} autoFocusSearch />
    {feedback}
    <DialogFooter className="items-center sm:justify-between">
      <span className="text-xs text-ink3 tabular-nums">
        {selected.size > 0 ? t("limits.picker.selectedCount", { n: formatNumber(selected.size) }) : ""}
      </span>
      <div className="flex items-center gap-2">
        <Button type="button" variant="outline" onClick={onClose}>{t("limits.cancel")}</Button>
        <Button type="button" disabled={disabled || chosenMembers.length === 0} onClick={() => onSubmit(chosenMembers)}>
          {submitLabel(chosenMembers.length)}
        </Button>
      </div>
    </DialogFooter>
  </>;
}
