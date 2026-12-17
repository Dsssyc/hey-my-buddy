import { useEffect, useMemo, useRef, useState, type DragEvent, type HTMLAttributes } from "react";
import { cn } from "cn";
import { ArrowDownToLine, Layers, Plus } from "lucide-react";
import { useTranslation } from "react-i18next";
import { z } from "zod";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Dialog, DialogContent } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { ScrollArea } from "@/components/ui/scroll-area";
import { StateMark } from "@/components/ui/state-mark";
import { ApiError, errorText, type ConsoleApi } from "../api";
import { modelServiceKey } from "../console-data";
import { formatNumber } from "../i18n/format";
import { nonblankString, type QuotaGroup, type QuotaMember, type Snapshot } from "../types";
import { useViewPreference } from "../view-preferences";
import { useCooling } from "./cooling";
import { HarnessLogo } from "./HarnessLogo";
import type { BuddyLocation } from "./navigation";
import { GroupDetailPane, type QuotaDrag } from "./QuotaDetailPanes";
import { DEFAULT_QUOTA_LIMIT, QuotaAddMembersDialog, QuotaGroupForm, QuotaMoveDialog, type QuotaFields } from "./QuotaDialogs";
import {
  compareGroupSummaries,
  describeGroup,
  matchesGroup,
  providersByHarnessModel,
  quotaGroupElementId,
  splitName,
  visibleDefaultProviders,
  visibleSubtitle,
  type QuotaBadge,
  type QuotaGroupSummary,
} from "./quota-model";

const createReply = z.object({ groupId: nonblankString });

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

  const summaries = useMemo(
    () => groups.map(group => describeGroup(group, cooling)).sort(compareGroupSummaries),
    [cooling, groups],
  );

  const target = location.target ?? null;
  const [query, setQuery] = useState("");
  const [showDisabled, setShowDisabled, setShowDisabledForView] = useViewPreference("quota.showDisabled");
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
  const targetRef = useRef(target);
  activeRef.current = active;
  targetRef.current = target;
  const disabled = !canWrite || busy;

  const needle = query.trim().toLowerCase();
  const hasEnabledOrActive = summaries.some(summary => summary.isVisibleWhenEnabledOnly);
  const hasHiddenDisabled = summaries.some(summary => !summary.isVisibleWhenEnabledOnly || summary.disabledMemberCount > 0);
  const effectiveShowDisabled = showDisabled || !hasEnabledOrActive;

  const visiblePool = useMemo(
    () => effectiveShowDisabled ? summaries : summaries.filter(summary => summary.isVisibleWhenEnabledOnly),
    [effectiveShowDisabled, summaries],
  );

  const filteredSummaries = useMemo(
    () => needle ? visiblePool.filter(summary => matchesGroup(summary.group, needle, nodesById)) : visiblePool,
    [needle, nodesById, visiblePool],
  );

  const hiddenMatchCount = useMemo(() => {
    if (!needle || effectiveShowDisabled) return 0;
    return summaries.filter(summary => !summary.isVisibleWhenEnabledOnly && matchesGroup(summary.group, needle, nodesById)).length;
  }, [effectiveShowDisabled, needle, nodesById, summaries]);

  const visibleProviders = useMemo(() => visibleDefaultProviders(filteredSummaries), [filteredSummaries]);
  const featuredSummaries = useMemo(() => filteredSummaries.filter(summary => summary.isFeatured), [filteredSummaries]);
  const singleSummaries = useMemo(() => filteredSummaries.filter(summary => !summary.isFeatured), [filteredSummaries]);

  const selectedSummary = filteredSummaries.find(summary => summary.group.groupId === selectedGroupId)
    ?? filteredSummaries[0]
    ?? null;
  const detailKey = selectedSummary?.group.groupId ?? "__empty__";
  const [detailPanel, setDetailPanel] = useState({ detailKey, animated: false });
  if (detailPanel.detailKey !== detailKey) setDetailPanel({ detailKey, animated: active });

  useEffect(() => {
    if (!active || !target) { handledTarget.current = null; return; }
    if (handledTarget.current === target) return;
    handledTarget.current = target;
    setSelectedGroupId(target);
    const targeted = summaries.find(summary => summary.group.groupId === target);
    if (targeted && !targeted.isVisibleWhenEnabledOnly) setShowDisabledForView(true);
    setQuery("");
    if (!targeted) return;
    const frame = requestAnimationFrame(() => {
      const element = document.getElementById(quotaGroupElementId(target));
      if (element) {
        element.focus({ preventScroll: true });
        element.scrollIntoView?.({ block: "nearest" });
      }
    });
    return () => cancelAnimationFrame(frame);
  }, [active, setShowDisabledForView, summaries, target]);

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

  function createGroupWithMembers(fields: QuotaFields, member?: QuotaMember): Mutation {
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
      if (!createdId || !activeRef.current) return;
      setQuery("");
      if (member && member.enabledEffortCount === 0) setShowDisabledForView(true);
      setSelectedGroupId(createdId);
      if (targetRef.current) onNavigate({ view: "quota" });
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
          ? createGroupWithMembers({ name: splitName(member, groups), concurrencyLimit: DEFAULT_QUOTA_LIMIT }, member)
          : assignMembers(destination.groupId, [member]));
      },
    };
  }

  const totalMembers = useMemo(() => groups.reduce((sum, group) => sum + group.members.length, 0), [groups]);
  const enabledGroupCount = useMemo(() => summaries.filter(summary => summary.hasEnabled).length, [summaries]);
  const sharedCount = useMemo(() => groups.filter(group => group.members.length > 1).length, [groups]);
  const activeCount = useMemo(() => groups.reduce((sum, group) => sum + group.active, 0), [groups]);

  const feedback = failure && <div className="flex flex-wrap items-center gap-2 text-sm text-fail" role="alert">
    <span className="wrap-anywhere">{t("quota.failed")} {errorText(failure.error)}</span>
    <Button type="button" variant="outline" size="sm" disabled={disabled} onClick={() => void run(failure.retry)}>{t("quota.retry")}</Button>
  </div>;

  function renderBadge(badge: QuotaBadge | null) {
    if (!badge) return null;
    if (badge.kind === "empty") {
      return <span className="shrink-0 text-xs text-ink3">{t("quota.badges.empty")}</span>;
    }
    if (badge.kind === "crossHarness") {
      return <span className="shrink-0 text-xs font-medium text-live tabular-nums">{t("quota.badges.crossHarness", { n: formatNumber(badge.count) })}</span>;
    }
    if (badge.kind === "multiNode") {
      return <span className="shrink-0 text-xs text-live tabular-nums">{t("quota.badges.multiNode", { n: formatNumber(badge.count) })}</span>;
    }
    return <span className="shrink-0 text-xs text-live tabular-nums">{t("quota.badges.shared", { n: formatNumber(badge.count) })}</span>;
  }

  function renderGroupNavItem(summary: QuotaGroupSummary) {
    const { group, title, harnesses, isCooling, isActive, isFeatured, hasEnabled, badge } = summary;
    const subtitle = visibleSubtitle(summary, visibleProviders);
    const isSelected = selectedSummary?.group.groupId === group.groupId;
    const isDropTarget = over === group.groupId;
    const isValidDrop = drag !== null && drag.group.groupId !== group.groupId;
    const ratio = Math.min(group.active / Math.max(group.effectiveLimit, 1), 1) * 100;
    const barTone = isCooling || group.active >= group.effectiveLimit ? "bg-hand-mark" : "bg-live";
    const showBar = isActive || isCooling;

    return <button key={group.groupId} type="button" {...dropEvents(group)}
      data-slot="quota-group-nav" data-group-id={group.groupId} data-drop-active={isDropTarget || undefined}
      aria-current={isSelected ? "true" : undefined}
      onClick={() => {
        setSelectedGroupId(group.groupId);
        if (target && target !== group.groupId) onNavigate({ view: "quota" });
      }}
      className={cn(
        "block w-full border-l-2 border-transparent px-4 text-left outline-none transition-colors duration-150 hover:bg-sunk focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-inset motion-reduce:transition-none",
        isFeatured ? "py-2.5" : "py-2",
        isSelected && "border-l-foreground bg-selected-row",
        isValidDrop && !isDropTarget && "hover:border-l-live/60",
        isDropTarget && "border-l-live bg-live/12 text-foreground",
        !hasEnabled && !isActive && !isCooling && !summary.isEmpty && "opacity-70",
      )}>
      <span className="flex min-w-0 items-center gap-2 text-xs">
        {isCooling ? <StateMark kind="hand" /> : harnesses.length > 0
          ? <span className="inline-flex shrink-0 items-center gap-0.5">
              {harnesses.slice(0, 3).map(harness => <HarnessLogo key={harness} harness={harness} className="size-4" />)}
            </span>
          : <Layers size={14} aria-hidden="true" className="shrink-0 text-ink3" />}
        <span className={cn("min-w-0 flex-1 truncate", isSelected || isFeatured ? "font-medium text-foreground" : "text-foreground")}>
          {title}
        </span>{" "}
        {renderBadge(badge)}
        <span className={cn("shrink-0 text-xs tabular-nums",
          isCooling || group.active >= group.effectiveLimit ? "text-hand font-medium" : isActive ? "text-live font-medium" : "text-ink3")}>
          {formatNumber(group.active)}/{formatNumber(group.effectiveLimit)}
        </span>
      </span>
      {(subtitle || showBar) && <span className="mt-1 flex items-center gap-2 pl-6">
        {subtitle && <span className="min-w-0 truncate text-xs text-ink3">{subtitle}</span>}
        {showBar && <span className="h-1 min-w-0 flex-1 bg-line" aria-hidden="true">
          <span className={cn("block h-full", barTone)} style={{ width: `${ratio}%` }} />
        </span>}
      </span>}
    </button>;
  }

  const formGroup = liveDialog?.kind === "edit" ? liveDialog.group : undefined;
  const splitMember = liveDialog?.kind === "create" ? liveDialog.member : undefined;

  return <section aria-label={t("sections.quota")} className="view-presence flex min-h-0 min-w-0 flex-1 flex-col bg-card">
    <div data-slot="quota-toolbar" className="shrink-0 border-b bg-card px-4 py-2 sm:px-6">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <p className="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-ink2 tabular-nums sm:text-sm" role="status">
          <span>{t("quota.groupCount", { count: groups.length, n: formatNumber(groups.length) })}</span>
          <span>{t("quota.enabledGroupCount", { n: formatNumber(enabledGroupCount) })}</span>
          {sharedCount > 0 && <span>{t("quota.sharedCount", { n: formatNumber(sharedCount) })}</span>}
          <span className={activeCount > 0 ? "text-live" : undefined}>{t("quota.activeCount", { n: formatNumber(activeCount) })}</span>
          <span className={cooling.size ? "text-hand" : undefined}>{t("quota.coolingCount", { n: formatNumber(cooling.size) })}</span>
        </p>
        <Button type="button" ref={newButton} variant="outline" size="sm" disabled={disabled}
          onClick={event => open({ kind: "create" }, event.currentTarget)}>
          <Plus size={14} aria-hidden="true" />
          {t("quota.newGroup")}
        </Button>
      </div>
      {!liveDialog && feedback && <div className="mt-2">{feedback}</div>}
    </div>

    <div className="flex min-h-0 min-w-0 flex-1 flex-col md:flex-row">
      <aside data-slot="quota-sidebar"
        className="flex max-h-[38vh] min-w-0 shrink-0 flex-col border-b bg-card md:max-h-none md:w-[328px] md:border-r md:border-b-0 lg:w-[356px]">
        <div className="space-y-2.5 border-b px-4 py-3">
          <Input type="search" value={query} onChange={event => setQuery(event.target.value)}
            aria-label={t("quota.search")} placeholder={t("quota.search")}
            className="h-8 text-xs shadow-none" />
          {hasEnabledOrActive && hasHiddenDisabled && <div className="flex items-center justify-between gap-2 text-xs text-ink2">
            <label className="flex items-center gap-2">
              <Checkbox checked={showDisabled} onCheckedChange={checked => setShowDisabled(checked === true)} />
              {t("quota.showDisabled")}
            </label>
            <span className="text-xs text-ink3 tabular-nums">
              {formatNumber(filteredSummaries.length)} / {formatNumber(summaries.length)}
            </span>
          </div>}
        </div>

        <ScrollArea className="min-h-0 flex-1" viewportProps={{ className: "[&>div]:block!" }}>
          <nav aria-label={t("quota.listLabel")} className="py-2">
            {featuredSummaries.length > 0 && <div className="mb-2">
              {singleSummaries.length > 0 && <p className="px-4 py-1.5 text-xs font-medium text-ink3">{t("quota.sections.featured")}</p>}
              {featuredSummaries.map(renderGroupNavItem)}
            </div>}
            {singleSummaries.length > 0 && <div>
              {featuredSummaries.length > 0 && <p className="px-4 py-1.5 text-xs font-medium text-ink3">{t("quota.sections.single")}</p>}
              {singleSummaries.map(renderGroupNavItem)}
            </div>}
            {!filteredSummaries.length && <div className="space-y-2 px-4 py-6 text-center text-xs text-ink3">
              <p>{t(hiddenMatchCount > 0 ? "quota.noMatchesHidden" : groups.length ? "quota.noMatches" : "quota.empty")}</p>
              {hiddenMatchCount > 0 && <Button type="button" variant="outline" size="sm" onClick={() => setShowDisabled(true)}>
                {t("quota.showHiddenMatches", { n: formatNumber(hiddenMatchCount) })}
              </Button>}
            </div>}
          </nav>
        </ScrollArea>

        {drag && drag.group.members.length > 1 && <div {...dropEvents("split")}
          data-slot="quota-split-target" data-drop-active={over === "split" || undefined}
          className={cn(
            "flex shrink-0 items-center justify-center gap-1.5 border-t border-dashed border-line2 bg-card px-4 py-3 text-xs text-ink2 transition-colors duration-150 motion-reduce:transition-none",
            over === "split" && "border-live bg-live/10 text-foreground",
          )}>
          <ArrowDownToLine size={13} aria-hidden="true" />
          {t("quota.dropToSplit")}
        </div>}
      </aside>

      <ScrollArea key={detailKey} data-slot="quota-detail" className="min-h-0 min-w-0 flex-1 bg-background" viewportProps={{ className: "[&>div]:block!" }}>
        <div className={cn("mx-auto max-w-3xl px-4 py-5 sm:px-8 sm:py-6", detailPanel.animated && "panel-enter")}>
          {selectedSummary
            ? <GroupDetailPane summary={selectedSummary}
                localNodeId={localNodeId} nodesById={nodesById}
                showDisabled={effectiveShowDisabled}
                hasAddableMembers={totalMembers > selectedSummary.group.members.length}
                disabled={disabled}
                showProvider={showProvider}
                onShowDisabled={() => setShowDisabled(true)}
                onEdit={button => open({ kind: "edit", group: selectedSummary.group }, button)}
                onClear={() => void run(command("quota_redetect", { groupId: selectedSummary.group.groupId }))}
                onDelete={() => {
                  const deletingId = selectedSummary.group.groupId;
                  const send = command("quota_group_delete", { groupId: deletingId });
                  void run(async () => {
                    await send();
                    if (activeRef.current && targetRef.current === deletingId) onNavigate({ view: "quota" });
                  });
                }}
                onAddMembers={button => open({ kind: "add", group: selectedSummary.group }, button)}
                onSplit={member => void run(createGroupWithMembers(
                  { name: splitName(member, groups), concurrencyLimit: DEFAULT_QUOTA_LIMIT }, member))}
                onMove={(member, button) => open({ kind: "move", source: { group: selectedSummary.group, member } }, button)}
                onDragStart={(event: DragEvent, member) => {
                  if (disabled) { event.preventDefault(); return; }
                  event.dataTransfer.effectAllowed = "move";
                  event.dataTransfer.setData("text/plain", modelServiceKey(member));
                  setDrag({ group: selectedSummary.group, member });
                }}
                onDragEnd={endDrag} />
            : <p className="py-10 text-center text-sm text-ink3">{t(groups.length ? "quota.noMatches" : "quota.empty")}</p>}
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
              targets={summaries.filter(summary => summary.group.groupId !== liveDialog.source.group.groupId)}
              onMove={groupId => void run(assignMembers(groupId, [liveDialog.source.member]))}
              onNew={() => open({ kind: "create", member: liveDialog.source.member })} />
          : liveDialog.kind === "add"
            ? <QuotaAddMembersDialog key={`add:${liveDialog.group.groupId}`} group={liveDialog.group} summaries={summaries}
                localNodeId={localNodeId} showProvider={showProvider} feedback={feedback} disabled={disabled} onClose={close}
                onAdd={members => void run(assignMembers(liveDialog.group.groupId, members))} />
            : <QuotaGroupForm key={formGroup ? `edit:${formGroup.groupId}` : `create:${splitMember ? modelServiceKey(splitMember) : "new"}`}
                group={formGroup} member={splitMember} feedback={feedback}
                defaultName={splitMember ? splitName(splitMember, groups) : ""} disabled={disabled} onClose={close}
                onSave={fields => void run(formGroup ? command("quota_group_update", {
                  groupId: formGroup.groupId,
                  ...(fields.name !== formGroup.name ? { name: fields.name } : {}),
                  ...(fields.concurrencyLimit !== formGroup.effectiveLimit ? { concurrencyLimit: fields.concurrencyLimit } : {}),
                }) : createGroupWithMembers(fields, splitMember))} />}
      </DialogContent>}
    </Dialog>
  </section>;
}
