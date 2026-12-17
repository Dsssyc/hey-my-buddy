import { useEffect, useMemo, useRef, useState, type DragEvent, type HTMLAttributes } from "react";
import { cn } from "cn";
import { ArrowDownToLine, Plus } from "lucide-react";
import { useTranslation } from "react-i18next";
import { z } from "zod";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Dialog, DialogContent } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { ScrollArea } from "@/components/ui/scroll-area";
import { Segmented, SegmentedItem } from "@/components/ui/segmented";
import { StateMark } from "@/components/ui/state-mark";
import { ApiError, errorText, type ConsoleApi } from "../api";
import { harnessName } from "../buddy-display";
import { modelServiceKey } from "../console-data";
import { formatNumber } from "../i18n/format";
import { nonblankString, type QuotaGroup, type QuotaMember, type Snapshot } from "../types";
import { useCooling } from "./cooling";
import { HarnessLogo } from "./HarnessLogo";
import type { BuddyLocation } from "./navigation";
import { ArchiveDetailPane, GroupDetailPane, type QuotaDrag } from "./QuotaDetailPanes";
import { DEFAULT_QUOTA_LIMIT, QuotaAddMembersDialog, QuotaGroupForm, QuotaMoveDialog, type QuotaFields } from "./QuotaDialogs";
import {
  buildArchives,
  groupArchivesByHarness,
  isGroupFeatured,
  isGroupRelevant,
  matchesArchive,
  matchesGroup,
  primaryMergeGroup,
  providersByHarnessModel,
  quotaGroupElementId,
  splitName,
} from "./quota-archives";

const createReply = z.object({ groupId: nonblankString });

type Perspective = "models" | "groups";

type DialogState =
  | { kind: "create"; member?: QuotaMember }
  | { kind: "edit"; group: QuotaGroup }
  | { kind: "move"; source: QuotaDrag }
  | { kind: "add"; group: QuotaGroup };

type Mutation = () => Promise<unknown>;

function memberPayload({ nodeId, harness, provider, model }: QuotaMember) {
  return { nodeId, harness, provider, model };
}

export function QuotaGroupsView({ snapshot, api, refresh, canWrite, active, location, onNavigate }: {
  snapshot: Snapshot; api: ConsoleApi; refresh: () => Promise<Snapshot | null>;
  canWrite: boolean; active: boolean; location: BuddyLocation; onNavigate: (next: BuddyLocation) => void;
}) {
  const { t } = useTranslation("buddies");
  const { quotaGroups: groups, csrfToken, executionNodes } = snapshot;
  const localNodeId = executionNodes.find(node => node.isLocal)?.nodeId;
  const nodesById = useMemo(() => new Map(executionNodes.map(node => [node.nodeId, node])), [executionNodes]);
  const providersMap = useMemo(() => providersByHarnessModel(groups), [groups]);
  const showProvider = (member: QuotaMember) => (providersMap.get(JSON.stringify([member.harness, member.model]))?.size ?? 0) > 1;
  const coolingKey = useCooling(groups).map(group => group.groupId).sort().join("\0");
  const cooling = useMemo(() => new Set(coolingKey ? coolingKey.split("\0") : []), [coolingKey]);
  const archives = useMemo(() => buildArchives(groups, cooling, localNodeId), [groups, cooling, localNodeId]);

  const target = location.target ?? null;
  const [perspective, setPerspective] = useState<Perspective>(() =>
    target || (!archives.length && groups.length > 0) ? "groups" : "models");
  const [query, setQuery] = useState("");
  const [showAll, setShowAll] = useState(false);
  const [selectedArchiveKey, setSelectedArchiveKey] = useState<string | null>(null);
  const [selectedGroupId, setSelectedGroupId] = useState<string | null>(target);

  const [dialog, setDialog] = useState<DialogState | null>(null);
  const [drag, setDrag] = useState<QuotaDrag | null>(null);
  const [over, setOver] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const sending = useRef(false);
  const [failure, setFailure] = useState<{ error: unknown; retry: Mutation } | null>(null);
  const newButton = useRef<HTMLButtonElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const handledTarget = useRef<string | null>(null);
  const activeRef = useRef(active);
  const perspectiveRef = useRef(perspective);
  const targetRef = useRef(target);
  activeRef.current = active;
  perspectiveRef.current = perspective;
  targetRef.current = target;
  const disabled = !canWrite || busy;

  const needle = query.trim().toLowerCase();

  const filteredArchives = useMemo(() => {
    const base = showAll || needle ? archives : archives.filter(item => item.relevant);
    const effective = base.length > 0 || showAll || needle ? base : archives;
    return needle ? effective.filter(item => matchesArchive(item, needle, nodesById)) : effective;
  }, [archives, needle, nodesById, showAll]);

  const archiveSections = useMemo(() => groupArchivesByHarness(filteredArchives), [filteredArchives]);

  const sortedGroups = useMemo(() => [...groups].sort((a, b) => {
    const aFeatured = Number(isGroupFeatured(a, cooling));
    const bFeatured = Number(isGroupFeatured(b, cooling));
    if (bFeatured !== aFeatured) return bFeatured - aFeatured;
    const aCooling = Number(cooling.has(a.groupId));
    const bCooling = Number(cooling.has(b.groupId));
    if (bCooling !== aCooling) return bCooling - aCooling;
    if (b.active !== a.active) return b.active - a.active;
    if (b.members.length !== a.members.length) return b.members.length - a.members.length;
    return a.name.localeCompare(b.name);
  }), [cooling, groups]);

  const filteredGroups = useMemo(() => {
    const base = showAll || needle ? sortedGroups : sortedGroups.filter(group => isGroupRelevant(group, cooling));
    const effective = base.length > 0 || showAll || needle ? base : sortedGroups;
    return needle ? effective.filter(group => matchesGroup(group, needle, nodesById)) : effective;
  }, [cooling, needle, nodesById, showAll, sortedGroups]);

  const featuredGroups = useMemo(() => filteredGroups.filter(group => isGroupFeatured(group, cooling)), [cooling, filteredGroups]);
  const singleGroups = useMemo(() => filteredGroups.filter(group => !isGroupFeatured(group, cooling)), [cooling, filteredGroups]);

  const selectedArchive = filteredArchives.find(item => item.key === selectedArchiveKey)
    ?? archiveSections[0]?.items[0]
    ?? null;

  const selectedGroup = filteredGroups.find(group => group.groupId === selectedGroupId)
    ?? filteredGroups[0]
    ?? null;

  useEffect(() => {
    if (!active || !target) { handledTarget.current = null; return; }
    if (handledTarget.current === target) return;
    handledTarget.current = target;
    setPerspective("groups");
    setSelectedGroupId(target);
    const targetedGroup = groups.find(group => group.groupId === target);
    if (targetedGroup && !isGroupRelevant(targetedGroup, cooling)) setShowAll(true);
    setQuery("");
    if (!targetedGroup) return;
    const frame = requestAnimationFrame(() => {
      const element = document.getElementById(quotaGroupElementId(target));
      if (element) {
        element.focus({ preventScroll: true });
        element.scrollIntoView?.({ block: "nearest" });
      }
    });
    return () => cancelAnimationFrame(frame);
  }, [active, cooling, groups, target]);

  // Keep drag state clean even if the dragged row unmounts during a snapshot refresh.
  useEffect(() => {
    if (!drag) return;
    const stillPresent = groups.some(group =>
      group.groupId === drag.group.groupId
      && group.members.some(member => modelServiceKey(member) === modelServiceKey(drag.member)));
    if (!stillPresent) {
      setDrag(null);
      setOver(null);
      return;
    }
    const clear = () => { setDrag(null); setOver(null); };
    window.addEventListener("dragend", clear);
    return () => window.removeEventListener("dragend", clear);
  }, [drag, groups]);

  // Re-resolve dialog subjects against the live snapshot so renames/deletes stay consistent.
  const liveDialog = useMemo<DialogState | null>(() => {
    if (!dialog) return null;
    if (dialog.kind === "edit" || dialog.kind === "add") {
      const group = groups.find(item => item.groupId === dialog.group.groupId);
      return group ? { kind: dialog.kind, group } : null;
    }
    if (dialog.kind === "move") {
      const group = groups.find(item => item.groupId === dialog.source.group.groupId);
      const member = group?.members.find(item => modelServiceKey(item) === modelServiceKey(dialog.source.member));
      return group && member ? { kind: "move", source: { group, member } } : null;
    }
    if (dialog.member) {
      const memberKey = modelServiceKey(dialog.member);
      const liveMember = groups.flatMap(group => group.members).find(item => modelServiceKey(item) === memberKey);
      return liveMember ? { kind: "create", member: liveMember } : null;
    }
    return dialog;
  }, [dialog, groups]);

  useEffect(() => {
    if (dialog && !liveDialog && !busy) {
      setDialog(null);
      setFailure(null);
    }
  }, [busy, dialog, liveDialog]);

  function openGroup(groupId: string) {
    setQuery("");
    setPerspective("groups");
    setSelectedGroupId(groupId);
    const chosen = groups.find(group => group.groupId === groupId);
    if (chosen && !isGroupRelevant(chosen, cooling)) setShowAll(true);
    if (target && target !== groupId) onNavigate({ view: "quota" });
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
        // A split may have committed the new group before a failed assignment.
        await refresh();
      } finally {
        sending.current = false;
        setBusy(false);
      }
    }
    setDialog(null);
  }

  function assignMembers(groupId: string, members: QuotaMember[]): Mutation {
    return command("quota_group_assign", { groupId, members: members.map(memberPayload) });
  }

  function createGroupWithMembers(
    fields: QuotaFields,
    member?: QuotaMember,
    focusMode: "always" | "ifGroups" | "never" = "ifGroups",
  ): Mutation {
    const createGroup = command("quota_group_create", fields);
    let createdId: string | undefined;
    let assign: Mutation | undefined;
    return async () => {
      if (!createdId) {
        const reply = createReply.safeParse(await createGroup());
        if (!reply.success) throw new ApiError("INVALID_RESPONSE", t("quota.createReply"));
        createdId = reply.data.groupId;
        if (member) assign = assignMembers(createdId, [member]);
      }
      await assign?.();
      if (!createdId || !activeRef.current || focusMode === "never") return;
      if (focusMode === "always" || perspectiveRef.current === "groups") {
        setQuery("");
        setPerspective("groups");
        setSelectedGroupId(createdId);
        if (targetRef.current) onNavigate({ view: "quota" });
      }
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

  function dropEvents(destination: QuotaGroup | "split"): HTMLAttributes<HTMLElement> {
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
          ? createGroupWithMembers({ name: splitName(member, groups), concurrencyLimit: DEFAULT_QUOTA_LIMIT }, member, "ifGroups")
          : assignMembers(destination.groupId, [member]));
      },
    };
  }

  const totalMembers = useMemo(() => groups.reduce((sum, group) => sum + group.members.length, 0), [groups]);
  const sharedCount = useMemo(() => groups.filter(group => group.members.length > 1).length, [groups]);
  const activeCount = useMemo(() => groups.reduce((sum, group) => sum + group.active, 0), [groups]);
  const totalSidebarCount = perspective === "models" ? archives.length : groups.length;
  const visibleSidebarCount = perspective === "models" ? filteredArchives.length : filteredGroups.length;
  const hasHiddenItems = perspective === "models"
    ? archives.some(item => !item.relevant)
    : groups.some(group => !isGroupRelevant(group, cooling));

  const feedback = failure && <div className="flex flex-wrap items-center gap-2 text-sm text-fail" role="alert">
    <span className="wrap-anywhere">{t("quota.failed")} {errorText(failure.error)}</span>
    <Button type="button" variant="outline" size="sm" disabled={disabled} onClick={() => void run(failure.retry)}>{t("quota.retry")}</Button>
  </div>;

  function renderGroupNavItem(group: QuotaGroup) {
    const isSelected = selectedGroup?.groupId === group.groupId;
    const isCooling = cooling.has(group.groupId);
    const isDropTarget = over === group.groupId;
    const ratio = Math.min(group.active / Math.max(group.effectiveLimit, 1), 1) * 100;
    const barTone = isCooling || group.active >= group.effectiveLimit ? "bg-hand-mark" : "bg-live";
    return <button key={group.groupId} type="button" {...dropEvents(group)}
      data-slot="quota-group-nav" data-group-id={group.groupId} data-drop-active={isDropTarget || undefined}
      aria-current={isSelected ? "true" : undefined}
      onClick={() => {
        setSelectedGroupId(group.groupId);
        if (target && target !== group.groupId) onNavigate({ view: "quota" });
      }}
      className={cn(
        "block w-full border-l-2 border-transparent px-4 py-2.5 text-left outline-none transition-colors duration-150 hover:bg-sunk focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-inset motion-reduce:transition-none",
        isSelected && "border-l-foreground bg-selected-row",
        isDropTarget && "border-l-live bg-live/12 text-foreground",
      )}>
      <span className="flex min-w-0 items-center gap-2 text-xs">
        {isCooling && <StateMark kind="hand" />}
        <span className={cn("min-w-0 flex-1 truncate", isSelected ? "font-medium text-foreground" : "text-foreground")}>
          {group.name}
        </span>{" "}
        <span className={cn("shrink-0 text-xs tabular-nums",
          isCooling || group.active >= group.effectiveLimit ? "text-hand" : group.active > 0 ? "text-live" : "text-ink3")}>
          {formatNumber(group.active)}/{formatNumber(group.effectiveLimit)}
        </span>
      </span>{" "}
      <span className="mt-1.5 flex items-center gap-2">
        <span className="h-1 min-w-0 flex-1 bg-line" aria-hidden="true">
          <span className={cn("block h-full", barTone)} style={{ width: `${ratio}%` }} />
        </span>
        <span className="shrink-0 text-xs text-ink3 tabular-nums">
          {group.members.length === 0
            ? t("quota.group.emptyTag")
            : group.members.length === 1
              ? t("quota.group.memberCountOne")
              : t("quota.group.memberCount", { n: formatNumber(group.members.length) })}
        </span>
      </span>
    </button>;
  }

  const formGroup = liveDialog?.kind === "edit" ? liveDialog.group : undefined;
  const splitMember = liveDialog?.kind === "create" ? liveDialog.member : undefined;

  return <section aria-label={t("sections.quota")} className="view-presence flex min-h-0 min-w-0 flex-1 flex-col bg-card">
    <div data-slot="quota-toolbar" className="shrink-0 border-b bg-card px-4 py-2 sm:px-6">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p className="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-ink2 tabular-nums sm:text-sm" role="status">
          <span>{t("quota.groupCount", { count: groups.length, n: formatNumber(groups.length) })}</span>
          {sharedCount > 0 && <span>{t("quota.sharedCount", { n: formatNumber(sharedCount) })}</span>}
          <span className={activeCount > 0 ? "text-live" : undefined}>{t("quota.activeCount", { n: formatNumber(activeCount) })}</span>
          <span className={cooling.size ? "text-hand" : undefined}>{t("quota.coolingCount", { n: formatNumber(cooling.size) })}</span>
        </p>
        <Button ref={newButton} variant="outline" size="sm" disabled={disabled}
          onClick={event => open({ kind: "create" }, event.currentTarget)}>
          <Plus size={14} aria-hidden="true" />
          {t("quota.newGroup")}
        </Button>
      </div>
      {!liveDialog && feedback && <div className="mt-2">{feedback}</div>}
    </div>

    <div className="flex min-h-0 min-w-0 flex-1 flex-col md:flex-row">
      <aside data-slot="quota-sidebar"
        className="flex max-h-[38vh] min-w-0 shrink-0 flex-col border-b bg-card md:max-h-none md:w-[320px] md:border-r md:border-b-0 lg:w-[344px]">
        <div className="space-y-2.5 border-b px-4 py-3">
          <Segmented aria-label={t("quota.perspective.label")} value={perspective}
            onValueChange={value => {
              const next = value as Perspective;
              setPerspective(next);
              if (next === "models" && target) onNavigate({ view: "quota" });
            }}
            className="grid h-8 w-full grid-cols-2">
            <SegmentedItem value="models" className="px-2 text-xs">{t("quota.perspective.models")}</SegmentedItem>
            <SegmentedItem value="groups" className="px-2 text-xs">{t("quota.perspective.groups")}</SegmentedItem>
          </Segmented>
          <Input type="search" value={query} onChange={event => setQuery(event.target.value)}
            aria-label={t("quota.search")} placeholder={t("quota.search")}
            className="h-8 text-xs shadow-none" />
          {hasHiddenItems && <div className="flex items-center justify-between gap-2 text-xs text-ink2">
            <label className="flex items-center gap-2">
              <Checkbox checked={showAll} onCheckedChange={checked => setShowAll(checked === true)} />
              {t("quota.showAll", { n: formatNumber(totalSidebarCount) })}
            </label>
            <span className="text-xs text-ink3 tabular-nums">
              {formatNumber(visibleSidebarCount)} / {formatNumber(totalSidebarCount)}
            </span>
          </div>}
        </div>

        <ScrollArea className="min-h-0 flex-1" viewportProps={{ className: "[&>div]:block!" }}>
          {perspective === "models" ? <nav aria-label={t("quota.listLabel.models")} className="py-2">
            {archiveSections.map(section => <div key={section.harness} className="mb-2.5 last:mb-0">
              <div className="flex items-center gap-2 px-4 py-1.5 text-xs font-medium text-ink2">
                <HarnessLogo harness={section.harness} />
                <span className="min-w-0 flex-1 truncate">{harnessName(section.harness)}</span>
                <span className="text-xs font-normal text-ink3 tabular-nums">{formatNumber(section.items.length)}</span>
              </div>
              {section.items.map(item => {
                const isSelected = selectedArchive?.key === item.key;
                return <button key={item.key} type="button" data-slot="quota-archive-nav"
                  aria-current={isSelected ? "true" : undefined}
                  onClick={() => setSelectedArchiveKey(item.key)}
                  className={cn(
                    "flex w-full items-center gap-2 border-l-2 border-transparent px-4 py-2 text-left text-xs outline-none transition-colors duration-150 hover:bg-sunk focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-inset motion-reduce:transition-none",
                    isSelected && "border-l-foreground bg-selected-row",
                  )}>
                  <StateMark kind={item.cooling || item.isSplit ? "hand" : item.enabledTotal > 0 ? "live" : "idle"} />
                  <span className="min-w-0 flex-1">
                    <span className={cn("block truncate", isSelected ? "font-medium text-foreground" : "text-foreground")}>{item.model}</span>
                    {item.showProvider && <span className="block truncate text-xs text-ink3">{item.provider}</span>}
                  </span>{" "}
                  <span className="flex shrink-0 items-center gap-1.5 text-xs tabular-nums">
                    {item.isMultiNode && <span className={item.isSplit ? "text-hand" : "text-live"}>
                      {item.isSplit
                        ? t("quota.archive.splitBadge", { n: formatNumber(item.groups.length) })
                        : t("quota.archive.nodeCount", { n: formatNumber(item.instances.length) })}
                    </span>}
                    {!item.isMultiNode && item.enabledTotal > 0 && <span className="text-ink3">
                      {t("quota.enabled", { n: formatNumber(item.enabledTotal) })}
                    </span>}
                  </span>
                </button>;
              })}
            </div>)}
            {!archiveSections.length && <p className="px-4 py-6 text-center text-xs text-ink3">
              {t(archives.length ? "quota.noMatches" : groups.length ? "quota.emptyModels" : "quota.empty")}
            </p>}
          </nav> : <nav aria-label={t("quota.listLabel.groups")} className="py-2">
            {featuredGroups.length > 0 && <div className="mb-2">
              {singleGroups.length > 0 && <p className="px-4 py-1.5 text-xs font-medium text-ink3">{t("quota.sections.featured")}</p>}
              {featuredGroups.map(renderGroupNavItem)}
            </div>}
            {singleGroups.length > 0 && <div>
              {featuredGroups.length > 0 && <p className="px-4 py-1.5 text-xs font-medium text-ink3">{t("quota.sections.single")}</p>}
              {singleGroups.map(renderGroupNavItem)}
            </div>}
            {!filteredGroups.length && <p className="px-4 py-6 text-center text-xs text-ink3">
              {t(groups.length ? "quota.noMatches" : "quota.empty")}
            </p>}
          </nav>}
        </ScrollArea>

        {perspective === "groups" && drag && drag.group.members.length > 1 && <div {...dropEvents("split")}
          data-slot="quota-split-target" data-drop-active={over === "split" || undefined}
          className={cn(
            "flex shrink-0 items-center justify-center gap-1.5 border-t border-dashed border-line2 bg-card px-4 py-3 text-xs text-ink2 transition-colors duration-150 motion-reduce:transition-none",
            over === "split" && "border-live bg-live/10 text-foreground",
          )}>
          <ArrowDownToLine size={13} aria-hidden="true" />
          {t("quota.dropToSplit")}
        </div>}
      </aside>

      <ScrollArea data-slot="quota-detail" className="min-h-0 min-w-0 flex-1 bg-background" viewportProps={{ className: "[&>div]:block!" }}>
        <div className="mx-auto max-w-3xl px-4 py-5 sm:px-8 sm:py-6">
          {perspective === "models"
            ? (selectedArchive
              ? <ArchiveDetailPane archive={selectedArchive} cooling={cooling} localNodeId={localNodeId}
                  nodesById={nodesById} disabled={disabled}
                  onMergeAll={() => {
                    const primary = primaryMergeGroup(selectedArchive, localNodeId);
                    const toMove = selectedArchive.instances
                      .filter(item => item.group.groupId !== primary.groupId)
                      .map(item => item.member);
                    if (toMove.length) void run(assignMembers(primary.groupId, toMove));
                  }}
                  onOpenGroup={openGroup}
                  onEditGroup={(group, button) => open({ kind: "edit", group }, button)}
                  onClearCooling={groupId => void run(command("quota_redetect", { groupId }))}
                  onSplitMember={member => void run(createGroupWithMembers(
                    { name: splitName(member, groups), concurrencyLimit: DEFAULT_QUOTA_LIMIT }, member, "never"))}
                  onMoveMember={(group, member, button) => open({ kind: "move", source: { group, member } }, button)} />
              : <p className="py-10 text-center text-sm text-ink3">
                  {t(archives.length ? "quota.noMatches" : groups.length ? "quota.emptyModels" : "quota.empty")}
                </p>)
            : (selectedGroup
              ? <GroupDetailPane group={selectedGroup} cooling={cooling.has(selectedGroup.groupId)}
                  localNodeId={localNodeId} hasAddableMembers={totalMembers > selectedGroup.members.length}
                  disabled={disabled}
                  showProvider={showProvider}
                  onEdit={button => open({ kind: "edit", group: selectedGroup }, button)}
                  onClear={() => void run(command("quota_redetect", { groupId: selectedGroup.groupId }))}
                  onDelete={() => {
                    const deletingId = selectedGroup.groupId;
                    const send = command("quota_group_delete", { groupId: deletingId });
                    void run(async () => {
                      await send();
                      if (activeRef.current && targetRef.current === deletingId) onNavigate({ view: "quota" });
                    });
                  }}
                  onAddMembers={button => open({ kind: "add", group: selectedGroup }, button)}
                  onSplit={member => void run(createGroupWithMembers(
                    { name: splitName(member, groups), concurrencyLimit: DEFAULT_QUOTA_LIMIT }, member, "ifGroups"))}
                  onMove={(member, button) => open({ kind: "move", source: { group: selectedGroup, member } }, button)}
                  onDragStart={(event: DragEvent, member) => {
                    if (disabled) { event.preventDefault(); return; }
                    event.dataTransfer.effectAllowed = "move";
                    event.dataTransfer.setData("text/plain", modelServiceKey(member));
                    setDrag({ group: selectedGroup, member });
                  }}
                  onDragEnd={endDrag} />
              : <p className="py-10 text-center text-sm text-ink3">{t(groups.length ? "quota.noMatches" : "quota.empty")}</p>)}
        </div>
      </ScrollArea>
    </div>

    <Dialog open={active && liveDialog !== null} onOpenChange={value => { if (!value) close(); }}>
      {liveDialog && <DialogContent
        {...(liveDialog.kind !== "move" && liveDialog.kind !== "add" && !splitMember ? { "aria-describedby": undefined } : {})}
        className={cn("max-h-[calc(100dvh-2rem)] overflow-y-auto", liveDialog.kind === "add" && "sm:max-w-xl")}
        onCloseAutoFocus={event => {
          event.preventDefault();
          (trigger.current?.isConnected ? trigger.current : newButton.current)?.focus();
        }}>
        {liveDialog.kind === "move"
          ? <QuotaMoveDialog key={`move:${modelServiceKey(liveDialog.source.member)}`} member={liveDialog.source.member}
              feedback={feedback} disabled={disabled}
              targets={groups.filter(group => group.groupId !== liveDialog.source.group.groupId)}
              onMove={groupId => void run(assignMembers(groupId, [liveDialog.source.member]))}
              onNew={() => open({ kind: "create", member: liveDialog.source.member })} />
          : liveDialog.kind === "add"
            ? <QuotaAddMembersDialog key={`add:${liveDialog.group.groupId}`} group={liveDialog.group} groups={groups}
                localNodeId={localNodeId} showProvider={showProvider} feedback={feedback} disabled={disabled} onClose={close}
                onAdd={members => void run(assignMembers(liveDialog.group.groupId, members))} />
            : <QuotaGroupForm key={formGroup ? `edit:${formGroup.groupId}` : `create:${splitMember ? modelServiceKey(splitMember) : "new"}`}
                group={formGroup} member={splitMember} feedback={feedback}
                defaultName={splitMember ? splitName(splitMember, groups) : ""} disabled={disabled} onClose={close}
                onSave={fields => void run(formGroup ? command("quota_group_update", {
                  groupId: formGroup.groupId,
                  ...(fields.name !== formGroup.name ? { name: fields.name } : {}),
                  ...(fields.concurrencyLimit !== formGroup.effectiveLimit ? { concurrencyLimit: fields.concurrencyLimit } : {}),
                }) : createGroupWithMembers(fields, splitMember, splitMember ? "ifGroups" : "always"))} />}
      </DialogContent>}
    </Dialog>
  </section>;
}
