import { useEffect, useMemo, useRef, useState, type DragEvent, type HTMLAttributes } from "react";
import { cn } from "cn";
import { ArrowDownToLine, CircleHelp, Layers, Plus } from "lucide-react";
import { useTranslation } from "react-i18next";
import { z } from "zod";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Dialog, DialogContent } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { ScrollArea } from "@/components/ui/scroll-area";
import { Segmented, SegmentedItem } from "@/components/ui/segmented";
import { StateMark } from "@/components/ui/state-mark";
import { ApiError, errorText, type ConsoleApi } from "../api";
import { modelServiceKey } from "../console-data";
import { formatNumber } from "../i18n/format";
import {
  nonblankString,
  type ConcurrencyGroup,
  type CoolingGroup,
  type GroupMember,
  type Snapshot,
  type StandaloneCooling,
} from "../types";
import { useViewPreference } from "../view-preferences";
import { useCooling } from "./cooling";
import { ConcurrencyDetailPane, type ConcurrencyDrag } from "./ConcurrencyDetailPane";
import { CoolingDetailPane } from "./CoolingDetailPane";
import { HarnessLogo } from "./HarnessLogo";
import {
  ConcurrencyGroupForm,
  ConcurrencyMoveDialog,
  CoolingGroupCreateDialog,
  CoolingGroupDissolveDialog,
  CoolingGroupRenameDialog,
  DEFAULT_CONCURRENCY_LIMIT,
  type ConcurrencyFields,
} from "./LimitDialogs";
import { CoolingTime } from "./LimitUsage";
import { MemberPickerDialog, type PickerCandidate } from "./MemberPickerDialog";
import {
  allModelServices,
  compareConcurrencySummaries,
  compareCoolingSummaries,
  concurrencyGroupElementId,
  coolingGroupElementId,
  describeConcurrencyGroup,
  describeCoolingGroup,
  matchesGroup,
  memberPayload,
  providersByHarnessModel,
  splitName,
  suggestedCoolingName,
  visibleDefaultProviders,
  visibleSubtitle,
  type ConcurrencyBadge,
  type ConcurrencyGroupSummary,
} from "./limit-model";
import type { BuddyLocation, LimitSection } from "./navigation";

const createReply = z.object({ groupId: nonblankString });

type DialogState =
  | { kind: "concurrency-create"; members?: GroupMember[] }
  | { kind: "concurrency-edit"; group: ConcurrencyGroup }
  | { kind: "concurrency-move"; sourceGroupId: string; members: GroupMember[] }
  | { kind: "concurrency-add"; group: ConcurrencyGroup }
  | { kind: "cooling-create"; seed?: StandaloneCooling }
  | { kind: "cooling-rename"; group: CoolingGroup }
  | { kind: "cooling-add"; group: CoolingGroup }
  | { kind: "cooling-dissolve"; group: CoolingGroup };

type Mutation = () => Promise<unknown>;

export function ConcurrencyCoolingView({
  snapshot,
  api,
  refresh,
  canWrite,
  active,
  location,
  onNavigate,
}: {
  snapshot: Snapshot;
  api: ConsoleApi;
  refresh: () => Promise<Snapshot | null>;
  canWrite: boolean;
  active: boolean;
  location: BuddyLocation;
  onNavigate: (next: BuddyLocation) => void;
}) {
  const { t } = useTranslation("buddies");
  const { concurrencyGroups, coolingGroups, standaloneCooling, csrfToken, executionNodes } = snapshot;
  const localNodeId = executionNodes.find(node => node.isLocal)?.nodeId;
  const nodesById = useMemo(() => new Map(executionNodes.map(node => [node.nodeId, node])), [executionNodes]);
  const providersMap = useMemo(() => providersByHarnessModel(concurrencyGroups), [concurrencyGroups]);
  const showProvider = (member: GroupMember) => (providersMap.get(JSON.stringify([member.harness, member.model]))?.size ?? 0) > 1;

  const activeCoolingGroups = useCooling(coolingGroups);
  const activeCoolingGroupIds = useMemo(
    () => new Set(activeCoolingGroups.map(group => group.groupId)),
    [activeCoolingGroups],
  );
  const activeStandalone = useCooling(standaloneCooling);
  const activeCoolingTotal = activeCoolingGroups.length + activeStandalone.length;

  const concurrencySummaries = useMemo(
    () => concurrencyGroups.map(describeConcurrencyGroup).sort(compareConcurrencySummaries),
    [concurrencyGroups],
  );
  const coolingSummaries = useMemo(
    () => coolingGroups.map(group => describeCoolingGroup(group, activeCoolingGroupIds)).sort(compareCoolingSummaries),
    [activeCoolingGroupIds, coolingGroups],
  );

  const [section, setSection] = useState<LimitSection>(location.limitSection ?? "concurrency");
  const target = location.target ?? null;
  const [concurrencyQuery, setConcurrencyQuery] = useState("");
  const [coolingQuery, setCoolingQuery] = useState("");
  const [showDefaults, setShowDefaults] = useState(false);
  const [showDisabled, setShowDisabled, setShowDisabledForView] = useViewPreference("limits.showDisabled");
  const [selectedConcurrencyId, setSelectedConcurrencyId] = useState<string | null>(
    (location.limitSection ?? "concurrency") === "concurrency" ? target : null,
  );
  const [selectedCoolingId, setSelectedCoolingId] = useState<string | null>(
    location.limitSection === "cooling" ? target : null,
  );
  const [focusElementId, setFocusElementId] = useState<string | null>(null);

  const [dialog, setDialog] = useState<DialogState | null>(null);
  const [drag, setDrag] = useState<ConcurrencyDrag | null>(null);
  const [over, setOver] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const sending = useRef(false);
  const [failure, setFailure] = useState<{ error: unknown; retry: Mutation } | null>(null);
  const newButton = useRef<HTMLButtonElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const handledLocationKey = useRef<string | null>(null);
  const activeRef = useRef(active);
  const targetRef = useRef(target);
  activeRef.current = active;
  targetRef.current = target;
  const disabled = !canWrite || busy;

  // Sync deep-link location changes.
  useEffect(() => {
    if (!active || location.view !== "limits") { handledLocationKey.current = null; return; }
    const key = `${location.limitSection ?? ""}:${location.target ?? ""}`;
    if (handledLocationKey.current === key) return;
    handledLocationKey.current = key;
    if (location.limitSection) setSection(location.limitSection);
    if (!location.target) return;
    const effectiveSection = location.limitSection ?? "concurrency";
    if (effectiveSection === "concurrency") {
      setSelectedConcurrencyId(location.target);
      const targeted = concurrencySummaries.find(summary => summary.group.groupId === location.target);
      if (targeted && !targeted.isVisibleWhenEnabledOnly) setShowDisabledForView(true);
      setConcurrencyQuery("");
      if (targeted) setFocusElementId(concurrencyGroupElementId(location.target));
      return;
    }
    setSelectedCoolingId(location.target);
    setCoolingQuery("");
    if (coolingSummaries.some(summary => summary.group.groupId === location.target)) {
      setFocusElementId(coolingGroupElementId(location.target));
    }
  }, [active, concurrencySummaries, coolingSummaries, location.limitSection, location.target, location.view, setShowDisabledForView]);

  useEffect(() => {
    if (!active || !focusElementId) return;
    const element = document.getElementById(focusElementId);
    if (!element) return;
    element.focus({ preventScroll: true });
    element.scrollIntoView?.({ block: "nearest" });
    setFocusElementId(null);
  }, [active, focusElementId, section, selectedConcurrencyId, selectedCoolingId]);

  // Clear drag state if dragged member disappears on refresh.
  useEffect(() => {
    if (!drag) return;
    const stillPresent = concurrencyGroups.some(group =>
      group.groupId === drag.group.groupId
      && group.members.some(member => modelServiceKey(member) === modelServiceKey(drag.member)));
    if (!stillPresent) { setDrag(null); setOver(null); return; }
    const clear = () => { setDrag(null); setOver(null); };
    window.addEventListener("dragend", clear);
    return () => window.removeEventListener("dragend", clear);
  }, [concurrencyGroups, drag]);

  // Re-resolve dialog subjects against live snapshot.
  const liveDialog = useMemo<DialogState | null>(() => {
    if (!dialog) return null;
    if (dialog.kind === "concurrency-edit" || dialog.kind === "concurrency-add") {
      const group = concurrencyGroups.find(item => item.groupId === dialog.group.groupId);
      return group ? { kind: dialog.kind, group } : null;
    }
    if (dialog.kind === "concurrency-move") {
      const group = concurrencyGroups.find(item => item.groupId === dialog.sourceGroupId);
      if (!group) return null;
      const keySet = new Set(dialog.members.map(modelServiceKey));
      const members = group.members.filter(item => keySet.has(modelServiceKey(item)));
      return members.length ? { kind: "concurrency-move", sourceGroupId: group.groupId, members } : null;
    }
    if (dialog.kind === "concurrency-create" && dialog.members?.length) {
      const allByKey = new Map(allModelServices(concurrencyGroups).map(item => [modelServiceKey(item), item]));
      const liveMembers = dialog.members.map(item => allByKey.get(modelServiceKey(item))).filter((item): item is GroupMember => !!item);
      return liveMembers.length ? { kind: "concurrency-create", members: liveMembers } : null;
    }
    if (dialog.kind === "cooling-rename" || dialog.kind === "cooling-add" || dialog.kind === "cooling-dissolve") {
      const group = coolingGroups.find(item => item.groupId === dialog.group.groupId);
      return group ? { kind: dialog.kind, group } : null;
    }
    return dialog;
  }, [concurrencyGroups, coolingGroups, dialog]);

  useEffect(() => {
    if (dialog && !liveDialog && !busy) { setDialog(null); setFailure(null); }
  }, [busy, dialog, liveDialog]);

  // Filtered concurrency lists.
  const concurrencyNeedle = concurrencyQuery.trim().toLowerCase();
  const hasEnabledOrActive = concurrencySummaries.some(summary => summary.isVisibleWhenEnabledOnly);
  const hasHiddenDisabled = concurrencySummaries.some(summary => !summary.isVisibleWhenEnabledOnly || summary.disabledMemberCount > 0);
  const effectiveShowDisabled = showDisabled || !hasEnabledOrActive;

  const enabledScopedConcurrency = useMemo(
    () => effectiveShowDisabled
      ? concurrencySummaries
      : concurrencySummaries.filter(summary => summary.isVisibleWhenEnabledOnly || summary.group.groupId === target),
    [concurrencySummaries, effectiveShowDisabled, target],
  );
  const defaultGroupCount = useMemo(
    () => enabledScopedConcurrency.filter(({ group }) => group.members.length === 1 && group.limit === null && group.active === 0).length,
    [enabledScopedConcurrency],
  );
  const filteredConcurrency = useMemo(() => {
    if (concurrencyNeedle) return concurrencySummaries.filter(({ group }) => matchesGroup(group, concurrencyNeedle, nodesById));
    return enabledScopedConcurrency.filter(summary => {
      const { group } = summary;
      return group.groupId === target || summary.isEmpty || group.members.length > 1 || group.limit !== null || group.active > 0
        || (showDefaults && group.members.length === 1);
    });
  }, [concurrencyNeedle, concurrencySummaries, enabledScopedConcurrency, nodesById, showDefaults, target]);

  const visibleConcurrencyProviders = useMemo(() => visibleDefaultProviders(filteredConcurrency), [filteredConcurrency]);
  const featuredConcurrency = useMemo(() => filteredConcurrency.filter(summary => summary.isFeatured), [filteredConcurrency]);
  const singleConcurrency = useMemo(() => filteredConcurrency.filter(summary => !summary.isFeatured), [filteredConcurrency]);

  const selectedConcurrencySummary = filteredConcurrency.find(summary => summary.group.groupId === selectedConcurrencyId)
    ?? filteredConcurrency[0]
    ?? null;

  // Filtered cooling lists.
  const coolingNeedle = coolingQuery.trim().toLowerCase();
  const filteredCooling = useMemo(
    () => coolingNeedle ? coolingSummaries.filter(summary => matchesGroup(summary.group, coolingNeedle, nodesById)) : coolingSummaries,
    [coolingNeedle, coolingSummaries, nodesById],
  );
  const selectedCoolingSummary = filteredCooling.find(summary => summary.group.groupId === selectedCoolingId)
    ?? filteredCooling[0]
    ?? null;

  // Panel transition key.
  const detailKey = section === "concurrency"
    ? `c:${selectedConcurrencySummary?.group.groupId ?? "__empty__"}`
    : `k:${selectedCoolingSummary?.group.groupId ?? "__empty__"}`;
  const [detailPanel, setDetailPanel] = useState({ detailKey, animated: false });
  if (detailPanel.detailKey !== detailKey) setDetailPanel({ detailKey, animated: active });

  // Build candidate lists for MemberPickerDialog / CoolingGroupCreateDialog.
  const services = useMemo(() => allModelServices(concurrencyGroups), [concurrencyGroups]);
  const coolingGroupByService = useMemo(() => {
    const map = new Map<string, CoolingGroup>();
    for (const group of coolingGroups) {
      for (const member of group.members) map.set(modelServiceKey(member), group);
    }
    return map;
  }, [coolingGroups]);

  function concurrencyCandidatesFor(targetGroupId: string): PickerCandidate[] {
    const items: PickerCandidate[] = [];
    for (const summary of concurrencySummaries) {
      if (summary.group.groupId === targetGroupId) continue;
      for (const member of summary.group.members) {
        items.push({ key: modelServiceKey(member), member, currentLabel: summary.title });
      }
    }
    return items;
  }

  function coolingCandidatesFor(excludeGroupId?: string): PickerCandidate[] {
    const items: PickerCandidate[] = [];
    for (const member of services) {
      const key = modelServiceKey(member);
      const current = coolingGroupByService.get(key);
      if (excludeGroupId && current?.groupId === excludeGroupId) continue;
      items.push({ key, member, currentLabel: current?.name ?? null });
    }
    return items;
  }

  function command(operation: string, params: Record<string, unknown>): Mutation {
    const requestId = crypto.randomUUID();
    return () => api.command(operation, { ...params, requestId }, csrfToken);
  }

  async function run(send: Mutation) {
    if (!canWrite || sending.current) return;
    sending.current = true;
    setBusy(true); setFailure(null);
    try {
      try {
        await send();
      } catch (error) {
        setFailure({ error, retry: send });
        return;
      }
    } finally {
      try {
        await refresh();
      } finally {
        sending.current = false;
        setBusy(false);
      }
    }
    setDialog(null);
  }

  function createConcurrencyGroup(fields: ConcurrencyFields): Mutation {
    const send = command("concurrency_group_create", {
      name: fields.name,
      concurrencyLimit: fields.concurrencyLimit,
      ...(fields.members?.length ? { members: fields.members.map(memberPayload) } : {}),
    });
    return async () => {
      const reply = createReply.safeParse(await send());
      if (!reply.success) throw new ApiError("INVALID_RESPONSE", t("limits.createReply"));
      if (!activeRef.current) return;
      setConcurrencyQuery("");
      if (fields.members?.length && fields.members.every(member => member.enabledEffortCount === 0)) setShowDisabledForView(true);
      setSelectedConcurrencyId(reply.data.groupId);
      if (targetRef.current) onNavigate({ view: "limits", limitSection: "concurrency" });
    };
  }

  function createCoolingGroup(name: string, members: GroupMember[]): Mutation {
    const send = command("cooling_group_create", {
      name,
      ...(members.length ? { members: members.map(memberPayload) } : {}),
    });
    return async () => {
      const reply = createReply.safeParse(await send());
      if (!reply.success) throw new ApiError("INVALID_RESPONSE", t("limits.createReply"));
      if (!activeRef.current) return;
      setSection("cooling");
      setCoolingQuery("");
      setSelectedCoolingId(reply.data.groupId);
      if (targetRef.current) onNavigate({ view: "limits", limitSection: "cooling" });
    };
  }

  function open(next: DialogState, button?: HTMLButtonElement) {
    if (disabled) return;
    if (button) trigger.current = button;
    setFailure(null); setDialog(next);
  }

  function close() {
    if (busy) return;
    setFailure(null); setDialog(null);
  }

  function endDrag() { setDrag(null); setOver(null); }

  function dropEvents(destination: ConcurrencyGroup | "split"): HTMLAttributes<HTMLElement> {
    const key = destination === "split" ? destination : destination.groupId;
    const canDrop = !disabled && drag !== null && key !== drag.group.groupId;
    return {
      onDragOver: event => {
        if (!canDrop) return;
        event.preventDefault();
        event.dataTransfer.dropEffect = "move";
        setOver(key);
      },
      onDragLeave: event => {
        if (!(event.relatedTarget instanceof Node) || !event.currentTarget.contains(event.relatedTarget)) {
          setOver(previous => previous === key ? null : previous);
        }
      },
      onDrop: event => {
        if (!canDrop || !drag) return;
        event.preventDefault();
        const { member } = drag;
        endDrag();
        void run(destination === "split"
          ? createConcurrencyGroup({ name: splitName(member, concurrencyGroups), concurrencyLimit: DEFAULT_CONCURRENCY_LIMIT, members: [member] })
          : command("concurrency_group_assign", { groupId: destination.groupId, members: [memberPayload(member)] }));
      },
    };
  }

  const totalServices = services.length;
  const enabledConcurrencyCount = useMemo(() => concurrencySummaries.filter(summary => summary.hasEnabled).length, [concurrencySummaries]);
  const sharedConcurrencyCount = useMemo(() => concurrencyGroups.filter(group => group.members.length > 1).length, [concurrencyGroups]);
  const activeConcurrencyCount = useMemo(() => concurrencyGroups.reduce((sum, group) => sum + group.active, 0), [concurrencyGroups]);
  const groupedCoolingMembersCount = useMemo(() => coolingGroups.reduce((sum, group) => sum + group.members.length, 0), [coolingGroups]);

  const feedback = failure && <div className="flex flex-wrap items-center gap-2 text-sm text-fail" role="alert">
    <span className="wrap-anywhere">{t("limits.failed")} {errorText(failure.error)}</span>
    <Button type="button" variant="outline" size="sm" disabled={disabled} onClick={() => void run(failure.retry)}>{t("limits.retry")}</Button>
  </div>;

  function renderBadge(badge: ConcurrencyBadge | null) {
    if (!badge) return null;
    if (badge.kind === "empty") return <span className="shrink-0 text-xs text-ink3">{t("limits.concurrency.badges.empty")}</span>;
    if (badge.kind === "crossHarness") return <span className="shrink-0 text-xs font-medium text-live tabular-nums">{t("limits.concurrency.badges.crossHarness", { n: formatNumber(badge.count) })}</span>;
    if (badge.kind === "multiNode") return <span className="shrink-0 text-xs text-live tabular-nums">{t("limits.concurrency.badges.multiNode", { n: formatNumber(badge.count) })}</span>;
    return <span className="shrink-0 text-xs text-live tabular-nums">{t("limits.concurrency.badges.shared", { n: formatNumber(badge.count) })}</span>;
  }

  function renderConcurrencyNavItem(summary: ConcurrencyGroupSummary) {
    const { group, title, harnesses, isActive, isFeatured, hasEnabled, badge } = summary;
    const subtitle = visibleSubtitle(summary, visibleConcurrencyProviders);
    const isSelected = selectedConcurrencySummary?.group.groupId === group.groupId;
    const isDropTarget = over === group.groupId;
    const isValidDrop = drag !== null && drag.group.groupId !== group.groupId;
    const ratio = Math.min(group.active / Math.max(group.effectiveLimit, 1), 1) * 100;
    const barTone = group.active >= group.effectiveLimit ? "bg-hand-mark" : "bg-live";

    return <button key={group.groupId} type="button" {...dropEvents(group)}
      data-slot="concurrency-group-nav" data-group-id={group.groupId} data-drop-active={isDropTarget || undefined}
      aria-current={isSelected ? "true" : undefined}
      onClick={() => {
        setSelectedConcurrencyId(group.groupId);
        if (target && target !== group.groupId) onNavigate({ view: "limits", limitSection: "concurrency" });
      }}
      className={cn(
        "block w-full border-l-2 border-transparent px-4 text-left outline-none transition-colors duration-150 hover:bg-sunk focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-inset motion-reduce:transition-none",
        isFeatured ? "py-2.5" : "py-2",
        isSelected && "border-l-foreground bg-selected-row",
        isValidDrop && !isDropTarget && "hover:border-l-live/60",
        isDropTarget && "border-l-live bg-live/12 text-foreground",
        !hasEnabled && !isActive && !summary.isEmpty && "opacity-70",
      )}>
      <span className="flex min-w-0 items-center gap-2 text-xs">
        {harnesses.length > 0
          ? <span className="inline-flex shrink-0 items-center gap-0.5">
              {harnesses.slice(0, 3).map(harness => <HarnessLogo key={harness} harness={harness} className="size-4" />)}
            </span>
          : <Layers size={14} aria-hidden="true" className="shrink-0 text-ink3" />}
        <span className={cn("min-w-0 flex-1 truncate", isSelected || isFeatured ? "font-medium text-foreground" : "text-foreground")}>
          {title}
        </span>{" "}
        {renderBadge(badge)}
        <span className={cn("shrink-0 text-xs tabular-nums",
          group.active >= group.effectiveLimit ? "font-medium text-hand" : isActive ? "font-medium text-live" : "text-ink3")}>
          {formatNumber(group.active)}/{formatNumber(group.effectiveLimit)}
        </span>
      </span>
      {(subtitle || isActive) && <span className="mt-1 flex items-center gap-2 pl-6">
        {subtitle && <span className="min-w-0 truncate text-xs text-ink3">{subtitle}</span>}
        {isActive && <span className="h-1 min-w-0 flex-1 bg-line" aria-hidden="true">
          <span className={cn("block h-full", barTone)} style={{ width: `${ratio}%` }} />
        </span>}
      </span>}
    </button>;
  }

  function switchSection(next: string) {
    if (next !== "concurrency" && next !== "cooling") return;
    setSection(next);
    onNavigate({ view: "limits", limitSection: next });
  }

  return <section aria-label={t("sections.limits")} className="view-presence flex min-h-0 min-w-0 flex-1 flex-col bg-card">
    <div data-slot="limits-toolbar" className="shrink-0 border-b bg-card px-4 py-2 sm:px-6">
      <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
        <div className="flex items-center gap-1.5">
          <Segmented value={section} aria-label={t("limits.tabs.label")} onValueChange={switchSection} className="h-7 bg-sunk">
            <SegmentedItem value="concurrency" className="px-3 text-xs">{t("limits.tabs.concurrency")}</SegmentedItem>
            <SegmentedItem value="cooling" className="px-3 text-xs">
              <span className="inline-flex items-center gap-1.5">
                <span>{t("limits.tabs.cooling")}</span>
                {activeCoolingTotal > 0 && <span data-slot="cooling-tab-badge" className={cn("inline-flex items-center gap-1 font-medium tabular-nums",
                  section === "cooling" ? "opacity-90" : "text-hand")}>
                  <span className="size-1.5 rounded-full bg-hand-mark" aria-hidden="true" />
                  {formatNumber(activeCoolingTotal)}
                </span>}
              </span>
            </SegmentedItem>
          </Segmented>
          <Popover>
            <PopoverTrigger asChild>
              <Button type="button" variant="ghost" size="icon-sm" data-slot="limits-help" aria-label={t("limits.help.label")}>
                <CircleHelp aria-hidden="true" />
              </Button>
            </PopoverTrigger>
            <PopoverContent role="dialog" aria-label={t("limits.help.label")} side="bottom" align="start" sideOffset={8} collisionPadding={16}
              className="w-96 max-w-[calc(100vw-2rem)] space-y-3 text-sm leading-relaxed">
              <div className="space-y-1">
                <p className="font-semibold text-foreground">{t("limits.help.concurrencyTitle")}</p>
                <p className="text-ink2">{t("limits.help.concurrencyBody")}</p>
              </div>
              <div className="space-y-1 border-t pt-2.5">
                <p className="font-semibold text-foreground">{t("limits.help.coolingTitle")}</p>
                <p className="text-ink2">{t("limits.help.coolingBody")}</p>
              </div>
              <p className="border-t pt-2.5 text-xs text-ink3">{t("limits.help.orthogonal")}</p>
            </PopoverContent>
          </Popover>
        </div>

        {section === "concurrency" ? <p className="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-ink2 tabular-nums sm:text-sm" role="status">
          <span>{t("limits.concurrency.groupCount", { n: formatNumber(concurrencyGroups.length) })}</span>
          <span>{t("limits.concurrency.enabledGroupCount", { n: formatNumber(enabledConcurrencyCount) })}</span>
          {sharedConcurrencyCount > 0 && <span>{t("limits.concurrency.sharedCount", { n: formatNumber(sharedConcurrencyCount) })}</span>}
          <span className={activeConcurrencyCount > 0 ? "text-live" : undefined}>{t("limits.concurrency.activeCount", { n: formatNumber(activeConcurrencyCount) })}</span>
        </p> : <p className="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-ink2 tabular-nums sm:text-sm" role="status">
          <span>{t("limits.cooling.groupCount", { n: formatNumber(coolingGroups.length) })}</span>
          {groupedCoolingMembersCount > 0 && <span>{t("limits.cooling.groupedCount", { n: formatNumber(groupedCoolingMembersCount) })}</span>}
          <span className={activeCoolingTotal > 0 ? "text-hand" : undefined}>{t("limits.cooling.activeCoolingCount", { n: formatNumber(activeCoolingTotal) })}</span>
        </p>}

        <Button type="button" ref={newButton} variant="outline" size="sm" className="ml-auto" disabled={disabled}
          onClick={event => open(section === "concurrency" ? { kind: "concurrency-create" } : { kind: "cooling-create" }, event.currentTarget)}>
          <Plus size={14} aria-hidden="true" />
          {t(section === "concurrency" ? "limits.concurrency.newGroup" : "limits.cooling.newGroup")}
        </Button>
      </div>
      {!liveDialog && feedback && <div className="mt-2">{feedback}</div>}
    </div>

    {section === "concurrency" ? <div className="flex min-h-0 min-w-0 flex-1 flex-col md:flex-row">
      <aside data-slot="concurrency-sidebar"
        className="flex max-h-[38vh] min-w-0 shrink-0 flex-col border-b bg-card md:max-h-none md:w-[328px] md:border-r md:border-b-0 lg:w-[356px]">
        <div className="space-y-2.5 border-b px-4 py-3">
          <Input type="search" value={concurrencyQuery} onChange={event => setConcurrencyQuery(event.target.value)}
            aria-label={t("limits.concurrency.search")} placeholder={t("limits.concurrency.search")}
            className="h-8 text-xs shadow-none" />
          {defaultGroupCount > 0 && <label className="flex items-center gap-2 text-xs text-ink2">
            <Checkbox checked={showDefaults} onCheckedChange={checked => setShowDefaults(checked === true)} />
            {t("limits.concurrency.showDefaults", { n: formatNumber(defaultGroupCount) })}
          </label>}
          {hasEnabledOrActive && hasHiddenDisabled && <div className="flex items-center justify-between gap-2 text-xs text-ink2">
            <label className="flex items-center gap-2">
              <Checkbox checked={showDisabled} onCheckedChange={checked => setShowDisabled(checked === true)} />
              {t("limits.showDisabled")}
            </label>
            <span className="text-xs text-ink3 tabular-nums">
              {formatNumber(filteredConcurrency.length)} / {formatNumber(concurrencySummaries.length)}
            </span>
          </div>}
        </div>

        <ScrollArea className="min-h-0 flex-1" viewportProps={{ className: "[&>div]:block!" }}>
          <nav aria-label={t("limits.concurrency.listLabel")} className="py-2">
            {featuredConcurrency.length > 0 && <div className="mb-2">
              {singleConcurrency.length > 0 && <p className="px-4 py-1.5 text-xs font-medium text-ink3">{t("limits.concurrency.sections.featured")}</p>}
              {featuredConcurrency.map(renderConcurrencyNavItem)}
            </div>}
            {singleConcurrency.length > 0 && <div>
              {featuredConcurrency.length > 0 && <p className="px-4 py-1.5 text-xs font-medium text-ink3">{t("limits.concurrency.sections.single")}</p>}
              {singleConcurrency.map(renderConcurrencyNavItem)}
            </div>}
            {!filteredConcurrency.length && <div className="space-y-2 px-4 py-6 text-center text-xs text-ink3">
              <p>{t(concurrencyNeedle ? "limits.concurrency.noMatches" :
                defaultGroupCount > 0 && !showDefaults ? "limits.concurrency.defaultsCollapsed" : "limits.concurrency.empty")}</p>
            </div>}
          </nav>
        </ScrollArea>

        {drag && drag.group.members.length > 1 && <div {...dropEvents("split")}
          data-slot="concurrency-split-target" data-drop-active={over === "split" || undefined}
          className={cn(
            "flex shrink-0 items-center justify-center gap-1.5 border-t border-dashed border-line2 bg-card px-4 py-3 text-xs text-ink2 transition-colors duration-150 motion-reduce:transition-none",
            over === "split" && "border-live bg-live/10 text-foreground",
          )}>
          <ArrowDownToLine size={13} aria-hidden="true" />
          {t("limits.concurrency.dropToSplit")}
        </div>}
      </aside>

      <ScrollArea key={detailKey} data-slot="concurrency-detail" className="min-h-0 min-w-0 flex-1 bg-background" viewportProps={{ className: "[&>div]:block!" }}>
        <div className={cn("mx-auto max-w-3xl px-4 py-5 sm:px-8 sm:py-6", detailPanel.animated && "panel-enter")}>
          {selectedConcurrencySummary
            ? <ConcurrencyDetailPane summary={selectedConcurrencySummary}
                localNodeId={localNodeId} nodesById={nodesById}
                showDisabled={effectiveShowDisabled}
                hasAddableMembers={totalServices > selectedConcurrencySummary.group.members.length}
                disabled={disabled}
                showProvider={showProvider}
                onShowDisabled={() => setShowDisabled(true)}
                onEdit={button => open({ kind: "concurrency-edit", group: selectedConcurrencySummary.group }, button)}
                onDelete={() => {
                  const deletingId = selectedConcurrencySummary.group.groupId;
                  const send = command("concurrency_group_delete", { groupId: deletingId });
                  void run(async () => {
                    await send();
                    if (activeRef.current && targetRef.current === deletingId) onNavigate({ view: "limits", limitSection: "concurrency" });
                  });
                }}
                onAddMembers={button => open({ kind: "concurrency-add", group: selectedConcurrencySummary.group }, button)}
                onSplit={members => {
                  if (members.length === 1) {
                    void run(createConcurrencyGroup({
                      name: splitName(members[0], concurrencyGroups),
                      concurrencyLimit: DEFAULT_CONCURRENCY_LIMIT,
                      members,
                    }));
                  } else {
                    open({ kind: "concurrency-create", members });
                  }
                }}
                onMove={(members, button) => open({ kind: "concurrency-move", sourceGroupId: selectedConcurrencySummary.group.groupId, members }, button)}
                onDragStart={(event: DragEvent, member) => {
                  if (disabled) { event.preventDefault(); return; }
                  event.dataTransfer.effectAllowed = "move";
                  event.dataTransfer.setData("text/plain", modelServiceKey(member));
                  setDrag({ group: selectedConcurrencySummary.group, member });
                }}
                onDragEnd={endDrag} />
            : <p className="py-10 text-center text-sm text-ink3">{t(concurrencyGroups.length ? "limits.concurrency.noMatches" : "limits.concurrency.empty")}</p>}
        </div>
      </ScrollArea>
    </div> : <div className="flex min-h-0 min-w-0 flex-1 flex-col bg-background">
      {activeCoolingTotal > 0 && <div data-slot="active-cooling-strip" className="shrink-0 border-b border-l-2 border-l-hand-mark bg-hand-wash px-4 py-2.5 sm:px-6">
        <div className="space-y-1.5">
          <p className="text-xs font-medium text-hand">
            {t("limits.cooling.activeBannerHeading", { n: formatNumber(activeCoolingTotal) })}
          </p>
          <ul className="divide-y divide-hand-mark/20 border-y border-hand-mark/25 bg-card">
            {activeCoolingGroups.map(group => <li key={`g:${group.groupId}`} data-slot="active-cooling-item"
              className="flex flex-wrap items-center justify-between gap-2 px-3 py-2 text-xs">
              <div className="flex min-w-0 flex-wrap items-center gap-2">
                <StateMark kind="hand" />
                <span className="font-medium text-foreground wrap-anywhere">{group.name}</span>
                <span className="text-ink3">{t("limits.cooling.groupEntryMeta", { n: formatNumber(group.members.length) })}</span>
                <CoolingTime until={group.coolingUntil!} />
              </div>
              <div className="flex shrink-0 items-center gap-1.5">
                <Button type="button" variant="ghost" size="sm" onClick={() => setSelectedCoolingId(group.groupId)}>
                  {t("limits.cooling.viewGroup")}
                </Button>
                <Button type="button" variant="outline" size="sm" disabled={disabled}
                  onClick={() => void run(command("cooling_clear", { groupId: group.groupId }))}>
                  {t("limits.clearCooling")}
                </Button>
              </div>
            </li>)}
            {activeStandalone.map(service => <li key={`s:${modelServiceKey(service)}`} data-slot="active-cooling-item"
              className="flex flex-wrap items-center justify-between gap-2 px-3 py-2 text-xs">
              <div className="flex min-w-0 flex-wrap items-center gap-2">
                <StateMark kind="hand" />
                <HarnessLogo harness={service.harness} className="size-3.5" />
                <span className="font-medium text-foreground wrap-anywhere">{service.model}</span>
                <span className={cn("border-l pl-1.5", service.nodeId === localNodeId ? "border-line2 text-ink2" : "border-live text-live")}>
                  {service.nodeAlias}
                </span>
                <span className="text-ink3">{t("limits.cooling.standaloneEntryMeta")}</span>
                <CoolingTime until={service.coolingUntil!} />
              </div>
              <div className="flex shrink-0 items-center gap-1.5">
                <Button type="button" variant="ghost" size="sm" disabled={disabled}
                  onClick={event => open({ kind: "cooling-create", seed: service }, event.currentTarget)}>
                  {t("limits.cooling.createFromStandalone")}
                </Button>
                <Button type="button" variant="outline" size="sm" disabled={disabled}
                  onClick={() => void run(command("cooling_clear", memberPayload(service)))}>
                  {t("limits.clearCooling")}
                </Button>
              </div>
            </li>)}
          </ul>
        </div>
      </div>}

      {coolingGroups.length === 0 ? <div data-slot="cooling-empty-state" className="flex min-h-0 flex-1 items-center justify-center px-6 py-12">
        <div className="max-w-lg space-y-4 text-center">
          <h2 className="text-base font-semibold text-foreground">{t("limits.cooling.emptyTitle")}</h2>
          <p className="text-sm leading-relaxed text-ink2">{t("limits.cooling.emptyBody")}</p>
          <div>
            <Button type="button" variant="outline" disabled={disabled}
              onClick={event => open({ kind: "cooling-create" }, event.currentTarget)}>
              <Plus size={14} aria-hidden="true" />
              {t("limits.cooling.newGroup")}
            </Button>
          </div>
        </div>
      </div> : <div className="flex min-h-0 min-w-0 flex-1 flex-col md:flex-row">
        <aside data-slot="cooling-sidebar"
          className="flex max-h-[38vh] min-w-0 shrink-0 flex-col border-b bg-card md:max-h-none md:w-[328px] md:border-r md:border-b-0 lg:w-[356px]">
          <div className="border-b px-4 py-3">
            <Input type="search" value={coolingQuery} onChange={event => setCoolingQuery(event.target.value)}
              aria-label={t("limits.cooling.search")} placeholder={t("limits.cooling.search")}
              className="h-8 text-xs shadow-none" />
          </div>
          <ScrollArea className="min-h-0 flex-1" viewportProps={{ className: "[&>div]:block!" }}>
            <nav aria-label={t("limits.cooling.listLabel")} className="py-2">
              {filteredCooling.map(summary => {
                const { group, harnesses, isCooling } = summary;
                const isSelected = selectedCoolingSummary?.group.groupId === group.groupId;
                return <button key={group.groupId} type="button"
                  data-slot="cooling-group-nav" data-group-id={group.groupId}
                  aria-current={isSelected ? "true" : undefined}
                  onClick={() => {
                    setSelectedCoolingId(group.groupId);
                    if (target && target !== group.groupId) onNavigate({ view: "limits", limitSection: "cooling" });
                  }}
                  className={cn(
                    "block w-full border-l-2 border-transparent px-4 py-2.5 text-left outline-none transition-colors duration-150 hover:bg-sunk focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-inset motion-reduce:transition-none",
                    isSelected && "border-l-foreground bg-selected-row",
                  )}>
                  <span className="flex min-w-0 items-center gap-2 text-xs">
                    {isCooling ? <StateMark kind="hand" /> : harnesses.length > 0
                      ? <span className="inline-flex shrink-0 items-center gap-0.5">
                          {harnesses.slice(0, 3).map(harness => <HarnessLogo key={harness} harness={harness} className="size-4" />)}
                        </span>
                      : <Layers size={14} aria-hidden="true" className="shrink-0 text-ink3" />}
                    <span className="min-w-0 flex-1 truncate font-medium text-foreground">{group.name}</span>
                    <span className="shrink-0 text-xs text-ink3 tabular-nums">
                      {t("limits.grouping.bucketCount", { n: formatNumber(group.members.length) })}
                    </span>
                  </span>
                  {isCooling && <span className="mt-1 block pl-6 text-xs">
                    <CoolingTime until={group.coolingUntil!} />
                  </span>}
                </button>;
              })}
              {!filteredCooling.length && <p className="px-4 py-6 text-center text-xs text-ink3">{t("limits.cooling.noMatches")}</p>}
            </nav>
          </ScrollArea>
        </aside>

        <ScrollArea key={detailKey} data-slot="cooling-detail" className="min-h-0 min-w-0 flex-1 bg-background" viewportProps={{ className: "[&>div]:block!" }}>
          <div className={cn("mx-auto max-w-3xl px-4 py-5 sm:px-8 sm:py-6", detailPanel.animated && "panel-enter")}>
            {selectedCoolingSummary
              ? <CoolingDetailPane summary={selectedCoolingSummary}
                  localNodeId={localNodeId} nodesById={nodesById}
                  hasAddableMembers={totalServices > selectedCoolingSummary.group.members.length}
                  disabled={disabled}
                  showProvider={showProvider}
                  onRename={button => open({ kind: "cooling-rename", group: selectedCoolingSummary.group }, button)}
                  onClearCooling={() => void run(command("cooling_clear", { groupId: selectedCoolingSummary.group.groupId }))}
                  onDissolve={button => {
                    const group = selectedCoolingSummary.group;
                    if (group.members.length > 0) {
                      open({ kind: "cooling-dissolve", group }, button);
                      return;
                    }
                    const deletingId = group.groupId;
                    const send = command("cooling_group_delete", { groupId: deletingId });
                    void run(async () => {
                      await send();
                      if (activeRef.current && targetRef.current === deletingId) onNavigate({ view: "limits", limitSection: "cooling" });
                    });
                  }}
                  onAddMembers={button => open({ kind: "cooling-add", group: selectedCoolingSummary.group }, button)}
                  onRemoveMembers={members => void run(command("cooling_group_assign", {
                    groupId: null,
                    members: members.map(memberPayload),
                  }))} />
              : <p className="py-10 text-center text-sm text-ink3">{t("limits.cooling.noMatches")}</p>}
          </div>
        </ScrollArea>
      </div>}
    </div>}

    <Dialog open={active && liveDialog !== null} onOpenChange={value => { if (!value) close(); }}>
      {liveDialog && <DialogContent
        {...(liveDialog.kind === "concurrency-edit" || liveDialog.kind === "cooling-rename" || (liveDialog.kind === "concurrency-create" && !liveDialog.members?.length) ? { "aria-describedby": undefined } : {})}
        className={cn(
          "max-h-[calc(100dvh-2rem)] overflow-y-auto",
          (liveDialog.kind === "concurrency-add" || liveDialog.kind === "cooling-add" || liveDialog.kind === "cooling-create") && "sm:max-w-2xl",
        )}
        onCloseAutoFocus={event => {
          event.preventDefault();
          (trigger.current?.isConnected ? trigger.current : newButton.current)?.focus();
        }}>
        {liveDialog.kind === "concurrency-move" && <ConcurrencyMoveDialog
          key={`c-move:${liveDialog.sourceGroupId}:${liveDialog.members.map(modelServiceKey).join(",")}`}
          members={liveDialog.members} feedback={feedback} disabled={disabled}
          targets={concurrencySummaries.filter(summary => summary.group.groupId !== liveDialog.sourceGroupId)}
          onMove={groupId => void run(command("concurrency_group_assign", {
            groupId, members: liveDialog.members.map(memberPayload),
          }))}
          onNew={() => open({ kind: "concurrency-create", members: liveDialog.members })} />}

        {liveDialog.kind === "concurrency-add" && <MemberPickerDialog
          key={`c-add:${liveDialog.group.groupId}`}
          title={t("limits.concurrency.addMembersTitle", {
            name: concurrencySummaries.find(item => item.group.groupId === liveDialog.group.groupId)?.title ?? liveDialog.group.name,
          })}
          description={t("limits.concurrency.addMembersHint")}
          submitLabel={n => t("limits.concurrency.addSubmit", { n: formatNumber(n) })}
          candidates={concurrencyCandidatesFor(liveDialog.group.groupId)}
          localNodeId={localNodeId} nodesById={nodesById} showProvider={showProvider}
          disabled={disabled} feedback={feedback} onClose={close}
          onSubmit={members => void run(command("concurrency_group_assign", {
            groupId: liveDialog.group.groupId,
            members: members.map(memberPayload),
          }))} />}

        {(liveDialog.kind === "concurrency-create" || liveDialog.kind === "concurrency-edit") && <ConcurrencyGroupForm
          key={liveDialog.kind === "concurrency-edit"
            ? `c-edit:${liveDialog.group.groupId}`
            : `c-create:${liveDialog.members?.map(modelServiceKey).join(",") ?? "new"}`}
          group={liveDialog.kind === "concurrency-edit" ? liveDialog.group : undefined}
          members={liveDialog.kind === "concurrency-create" ? liveDialog.members : undefined}
          defaultName={liveDialog.kind === "concurrency-create" && liveDialog.members?.length === 1
            ? splitName(liveDialog.members[0], concurrencyGroups) : ""}
          disabled={disabled} feedback={feedback} onClose={close}
          onSave={fields => void run(liveDialog.kind === "concurrency-edit"
            ? command("concurrency_group_update", {
                groupId: liveDialog.group.groupId,
                ...(fields.name !== liveDialog.group.name ? { name: fields.name } : {}),
                ...(fields.concurrencyLimit !== liveDialog.group.effectiveLimit ? { concurrencyLimit: fields.concurrencyLimit } : {}),
              })
            : createConcurrencyGroup(fields))} />}

        {liveDialog.kind === "cooling-create" && <CoolingGroupCreateDialog
          key={`k-create:${liveDialog.seed ? modelServiceKey(liveDialog.seed) : "new"}`}
          defaultName={liveDialog.seed ? suggestedCoolingName(liveDialog.seed, coolingGroups) : ""}
          initialSelectedKeys={liveDialog.seed ? [modelServiceKey(liveDialog.seed)] : undefined}
          candidates={coolingCandidatesFor()}
          localNodeId={localNodeId} nodesById={nodesById} showProvider={showProvider}
          disabled={disabled} feedback={feedback} onClose={close}
          onSave={(name, members) => void run(createCoolingGroup(name, members))} />}

        {liveDialog.kind === "cooling-rename" && <CoolingGroupRenameDialog
          key={`k-rename:${liveDialog.group.groupId}`}
          group={liveDialog.group} disabled={disabled} feedback={feedback} onClose={close}
          onSave={name => void run(command("cooling_group_update", { groupId: liveDialog.group.groupId, name }))} />}

        {liveDialog.kind === "cooling-add" && <MemberPickerDialog
          key={`k-add:${liveDialog.group.groupId}`}
          title={t("limits.cooling.addMembersTitle", { name: liveDialog.group.name })}
          description={t("limits.cooling.addMembersHint")}
          submitLabel={n => t("limits.cooling.addSubmit", { n: formatNumber(n) })}
          candidates={coolingCandidatesFor(liveDialog.group.groupId)}
          localNodeId={localNodeId} nodesById={nodesById} showProvider={showProvider}
          disabled={disabled} feedback={feedback} onClose={close}
          onSubmit={members => void run(command("cooling_group_assign", {
            groupId: liveDialog.group.groupId,
            members: members.map(memberPayload),
          }))} />}

        {liveDialog.kind === "cooling-dissolve" && <CoolingGroupDissolveDialog
          key={`k-dissolve:${liveDialog.group.groupId}`}
          group={liveDialog.group} disabled={disabled} feedback={feedback} onClose={close}
          onConfirm={() => {
            const deletingId = liveDialog.group.groupId;
            const send = command("cooling_group_delete", { groupId: deletingId });
            void run(async () => {
              await send();
              if (activeRef.current && targetRef.current === deletingId) onNavigate({ view: "limits", limitSection: "cooling" });
            });
          }} />}
      </DialogContent>}
    </Dialog>
  </section>;
}
