import i18n from "i18next";
import { useCopyState } from "../i18n/use-copy-state";
import { NOTICE_FADE_MS, useTimedNotice } from "../use-timed-notice";
import { useEffect, useMemo, useRef, useState } from "react";
import { cn } from "cn";
import { z } from "zod";
import { useTranslation } from "react-i18next";
import { Hint } from "@/components/hint";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Collapsible, CollapsibleContent } from "@/components/ui/collapsible";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { ScrollArea } from "@/components/ui/scroll-area";
import { StateMark } from "@/components/ui/state-mark";
import type { ConsoleApi } from "../api";
import { ApiError, errorText } from "../api";
import { harnessName } from "../buddy-display";
import { modelServiceKey, modelServices } from "../console-data";
import { withHistory } from "../draft";
import { AliasTag } from "../components/AliasTag";
import { formatNumber } from "../i18n/format";
import { ReasonMessage } from "../i18n/ReasonMessage";
import { isReason } from "../reason";
import type { Snapshot } from "../types";
import type { Editor } from "../use-editor";
import { MAX_HISTORY_BUDDIES, BUDDY_PAGE_SIZE, historySourceKey, useBuddyHistory } from "../use-buddy-history";
import { readViewPreference, useViewPreference } from "../view-preferences";
import { HarnessHeader } from "./HarnessHeader";
import { NodeScope } from "./NodeScope";
import { useCooling } from "./cooling";
import { ModelDrawer, buddyRowId } from "./ModelDrawer";
import { ModelLine } from "./ModelLine";
import { harnessBlocks, harnessStateText, listedModels, modelIdentity } from "./models";
import type { BuddyChip, ModelRow } from "./models";
import { buddyHash } from "./navigation";
import type { BuddyLocation } from "./navigation";
import type { useHarnessActions } from "./use-harness-actions";

const liveT = i18n.getFixedT(null, "buddies");
const removalResultSchema = z.object({
  removedBuddyIds: z.array(z.string()).min(1),
  removedModelServices: z.array(z.object({ nodeId: z.string(), harness: z.string(), provider: z.string(), model: z.string() })),
  duplicate: z.boolean(),
});

type Removal = { row: ModelRow; chip: BuddyChip | null; commandId?: string };


/**
 * One node-scoped directory, grouped by harness, with one model drawer.
 */
export function CatalogView({
  snapshot, editor, api, refresh, active, mutationsAvailable, location, onNavigate, hidden, actions,
  nodeId: controlledNodeId, onNodeChange, enabledCountByNode, offlineNodes,
}: {
  snapshot: Snapshot; editor: Editor; api: ConsoleApi; refresh: () => Promise<Snapshot | null>;
  /** The page is in front and this is the view it shows. */
  active: boolean; mutationsAvailable: boolean;
  location: BuddyLocation; onNavigate: (next: BuddyLocation) => void;
  hidden: boolean; actions: ReturnType<typeof useHarnessActions>;
  nodeId?: string; onNodeChange?: (nodeId: string) => void;
  enabledCountByNode?: ReadonlyMap<string, number>; offlineNodes?: ReadonlySet<string>;
}) {
  const { t } = useTranslation("buddies");
  const [selected, setSelected] = useState<string | null>(null);
  /** The buddy chosen on each model's list; a model keeps its choice while its drawer closes. */
  const [chosen, setChosen] = useState<Record<string, string>>({});
  const [query, setQuery] = useState("");
  const [internalNodeScope, setInternalNodeScope] = useState<string>();
  const [enabledOnly, setEnabledOnly, setEnabledOnlyForView] = useViewPreference("models.enabledOnly");
  const [showUnavailable, setShowUnavailable, setShowUnavailableForView] = useViewPreference("models.showUnavailable");
  /** Harnesses the user folded or unfolded, overriding the default. */
  const [folded, setFolded] = useState<Record<string, boolean>>({});
  /** Models this page's own discovery added, marked as new for this session. */
  const [fresh, setFresh] = useState<ReadonlySet<string>>(() => new Set());
  const [focusRequest, setFocusRequest] = useState<{ id: string; n: number } | null>(null);
  const handledLocation = useRef<string | null>(null);
  const [busy, setBusy] = useState(false), [error, setError] = useCopyState();
  const note = useTimedNotice();
  const [refused, setRefused] = useState(false);
  const [removal, setRemoval] = useState<Removal | null>(null);
  const [removalError, setRemovalError] = useState<{ failure: unknown } | null>(null);
  const removalTrigger = useRef<HTMLButtonElement | null>(null);
  const searchInput = useRef<HTMLInputElement>(null);

  const rawNodeScope = onNodeChange ? controlledNodeId : internalNodeScope;
  const setNodeScope = onNodeChange ?? setInternalNodeScope;
  const multiNode = snapshot.executionNodes.length > 1;
  const scopedNode = multiNode
    ? (snapshot.executionNodes.find(node => node.nodeId === rawNodeScope)
      ?? snapshot.executionNodes.find(node => node.isLocal)
      ?? snapshot.executionNodes[0])
    : undefined;
  const nodeId = scopedNode?.nodeId;
  const enableLock = scopedNode?.trustState === "revoked" ? t("nodeScope.revoked")
    : nodeId && offlineNodes?.has(nodeId) ? t("pane.locked.remoteOffline") : undefined;
  const derivedEnabledCounts = useMemo(() => {
    if (enabledCountByNode) return enabledCountByNode;
    const counts = new Map<string, number>();
    for (const node of snapshot.executionNodes) counts.set(node.nodeId, 0);
    for (const buddy of editor.view.buddies) {
      if (buddy.enabled) counts.set(buddy.nodeId, (counts.get(buddy.nodeId) ?? 0) + 1);
    }
    return counts;
  }, [editor.view.buddies, enabledCountByNode, snapshot.executionNodes]);

  const harnesses = actions.rowsFor(nodeId);
  const activeCoolingGroups = new Map(useCooling(snapshot.coolingGroups).map(group => [group.groupId, group.coolingUntil!]));
  const activeStandaloneCooling = new Map(useCooling(snapshot.standaloneCooling).map(item => [modelServiceKey(item), item.coolingUntil!]));
  const coolingUntilFor = (row: ModelRow) => (
    (row.coolingGroup ? activeCoolingGroups.get(row.coolingGroup.groupId) : undefined)
    ?? activeStandaloneCooling.get(row.key)
    ?? null
  );
  const sourceKey = historySourceKey(snapshot);
  const history = useBuddyHistory(api, snapshot.csrfToken, sourceKey,
    { query, harness: "", nodeId, enabled: active && showUnavailable, autoOpen: showUnavailable });
  const data = nodeId ? { ...editor.view, buddies: editor.view.buddies.filter(buddy => buddy.nodeId === nodeId) } : editor.view;
  const recorded = withHistory(snapshot, history.page);
  const nodeAvailableBuddies = data.buddies.filter(buddy => buddy.available);
  const nodeAvailableModels = modelServices(nodeAvailableBuddies).length;
  const nodeEnabledCount = data.buddies.filter(buddy => buddy.enabled).length;
  const nodeUnconfigured = nodeAvailableBuddies.length > 0 && nodeEnabledCount === 0;
  const otherNodeHasEnabled = scopedNode !== undefined && editor.view.buddies.some(buddy => buddy.enabled && buddy.nodeId !== scopedNode.nodeId);
  const scopeKey = nodeId ?? "__single__";
  const visible = useRef(!hidden);
  useEffect(() => { visible.current = !hidden; }, [hidden]);
  const [panel, setPanel] = useState({ scopeKey, animated: false });
  if (panel.scopeKey !== scopeKey) setPanel({ scopeKey, animated: visible.current && !hidden });

  const [autoRevealScope, setAutoRevealScope] = useState<string | null>(null);
  const autoHandledScope = useRef<string | null>(null);
  const autoBypassed = useRef(false);
  const previousScope = useRef(scopeKey);

  useEffect(() => {
    if (previousScope.current !== scopeKey) {
      previousScope.current = scopeKey;
      autoHandledScope.current = null;
      setAutoRevealScope(null);
      if (autoBypassed.current) {
        autoBypassed.current = false;
        if (!nodeUnconfigured && readViewPreference("models.enabledOnly")) {
          setEnabledOnlyForView(true);
        }
      }
    }
    if (!active) return;
    if (scopedNode && otherNodeHasEnabled && nodeUnconfigured && enabledOnly && autoHandledScope.current !== scopeKey) {
      autoHandledScope.current = scopeKey;
      autoBypassed.current = true;
      setEnabledOnlyForView(false);
      setAutoRevealScope(scopeKey);
    } else if (!nodeUnconfigured && autoRevealScope === scopeKey) {
      setAutoRevealScope(null);
    }
  }, [active, autoRevealScope, enabledOnly, nodeUnconfigured, otherNodeHasEnabled, scopeKey, scopedNode, setEnabledOnlyForView]);

  const listed = listedModels(data.buddies, { query, enabledOnly, showUnavailable });
  const listedKeys = new Set(listed.map(modelService => modelService.key));
  const blocks = harnessBlocks({
    listed: modelServices(data.buddies), data, recorded, harnesses, folded, fresh,
    unfoldReady: nodeUnconfigured && !enabledOnly,
  }).map(block => ({ ...block, modelCount: block.models.length, models: block.models.filter(row => listedKeys.has(row.key)) }));
  const healthBlocks = harnesses.filter(health => !data.buddies.some(buddy => buddy.harness === health.harness))
    .map(health => ({ harness: health.harness, name: harnessName(health.harness), state: health.status === "ready" ? null : health.status,
      reasons: [], folded: folded[health.harness] ?? true, models: [], modelCount: 0, providers: Object.keys(health.billingByProvider ?? {}), enabled: 0, total: 0 }));
  const recordedEnabledByHarness = useMemo(() => {
    const counts = new Map<string, number>();
    for (const buddy of snapshot.buddies) {
      if (nodeId && buddy.nodeId !== nodeId) continue;
      if (buddy.enabled) counts.set(buddy.harness, (counts.get(buddy.harness) ?? 0) + 1);
    }
    return counts;
  }, [nodeId, snapshot.buddies]);
  const sections = [...blocks, ...healthBlocks].map(block => {
    const health = harnesses.find(row => row.harness === block.harness);
    const state = health && health.status !== "ready" ? health.status : block.state;
    const publishedEnabled = recordedEnabledByHarness.get(block.harness) ?? 0;
    return { ...block, state, publishedEnabled };
  }).sort((a, b) => {
    const rank = (item: { state: string | null; publishedEnabled: number }) =>
      item.state !== null ? 2 : item.publishedEnabled > 0 ? 0 : 1;
    return rank(a) - rank(b);
  });
  const hasPublishedReady = sections.some(block => !block.state && block.publishedEnabled > 0);
  const isLowerGroup = (block: typeof sections[number]) =>
    block.state !== null || (hasPublishedReady && block.publishedEnabled === 0);
  const firstLowerIndex = hasPublishedReady || sections.some(block => !block.state)
    ? sections.findIndex(isLowerGroup)
    : -1;
  const showHarnessDivider = firstLowerIndex > 0;

  // The count on the filter is the table-wide number the board records, never
  // below what this view already holds; without the field it is the local count.
  const loadedUnavailable = data.buddies.filter(buddy => !buddy.available).length;
  const unavailableCount = typeof snapshot.unavailableBuddyCount === "number" && Number.isFinite(snapshot.unavailableBuddyCount)
    ? Math.max(snapshot.unavailableBuddyCount, loadedUnavailable) : loadedUnavailable;

  // A checked filter asks for every unavailable buddy, so the bounded pages
  // continue on their own; the hook's display budget is the hard stop, and this
  // counter keeps a server that repeats a cursor from being asked forever.
  const autoPages = useRef(0);
  useEffect(() => { autoPages.current = 0; }, [query, sourceKey, nodeId]);
  useEffect(() => {
    if (!showUnavailable) { autoPages.current = 0; return; }
    if (!active || history.error || history.loading || !history.hasMore) return;
    if (autoPages.current >= Math.ceil(MAX_HISTORY_BUDDIES / BUDDY_PAGE_SIZE)) return;
    autoPages.current += 1;
    history.loadMore();
  }, [active, showUnavailable, history.error, history.loading, history.hasMore, history.loadMore]);

  // Retained rows that were read join the view and, while editing, the draft. The
  // Content changes clear an older page before it could seed a baseline.
  useEffect(() => { editor.adoptHistory(history.page, sourceKey); }, [history.page, sourceKey]);

  useEffect(() => {
    if (active && location.nodeId) { setQuery(""); setSelected(null); }
  }, [active, location.nodeId]);

  // Deep selections cut through local filters without changing the saved preferences.
  useEffect(() => {
    if (!active || !location.target || handledLocation.current === buddyHash(location)) return;
    {
      const target = editor.view.buddies.find(buddy => location.targetKind === "model" ? modelServiceKey(buddy) === location.target : buddy.buddyId === location.target);
      if (!target) return;
      const modelService = modelServices(editor.view.buddies).find(row => row.key === modelServiceKey(target))!;
      const first = modelService.buddies.find(buddy => buddy.enabled) ?? modelService.buddies[0];
      const buddyId = location.targetKind === "model" ? first.buddyId : target.buddyId;
      setSelected(modelServiceKey(target)); setChosen(previous => ({ ...previous, [modelServiceKey(target)]: buddyId }));
      setQuery(""); setEnabledOnlyForView(false);
      if (multiNode && target.nodeId !== nodeId) setNodeScope(target.nodeId);
      if (!target.available) setShowUnavailableForView(true);
      setFolded(previous => ({ ...previous, [target.harness]: false }));
      setFocusRequest(previous => ({ id: buddyRowId(buddyId), n: (previous?.n ?? 0) + 1 }));
    }
    handledLocation.current = buddyHash(location);
  }, [location, active, editor.view.buddies, multiNode, nodeId, setEnabledOnlyForView, setNodeScope, setShowUnavailableForView]);
  useEffect(() => {
    if (!active || !focusRequest) return;
    const target = document.getElementById(focusRequest.id);
    target?.focus({ preventScroll: true }); target?.scrollIntoView?.({ block: "nearest" });
  }, [focusRequest, active]);

  function selectModel(row: ModelRow) {
    const opening = selected !== row.key;
    setSelected(opening ? row.key : null);
    if (opening) {
      // Opening a model pins its harness open: switching its last buddy off must not fold it away.
      setFolded(previous => ({ ...previous, [row.modelService.harness]: false }));
      const first = row.chips.find(chip => chip.buddy.enabled) ?? row.chips[0];
      setChosen(previous => ({ ...previous, [row.key]: first.buddy.buddyId }));
    }
    const next: BuddyLocation = opening ? { view: "models", targetKind: "model", target: row.key } : { view: "models" };
    handledLocation.current = buddyHash(next);
    onNavigate(next);
  }
  function selectBuddy(model: string, buddyId: string) {
    setChosen(previous => ({ ...previous, [model]: buddyId }));
    const next: BuddyLocation = { view: "models", targetKind: "buddy", target: buddyId };
    handledLocation.current = buddyHash(next);
    onNavigate(next);
  }
  function toggleEnabledOnly(next: boolean) {
    autoBypassed.current = false;
    autoHandledScope.current = scopeKey;
    setAutoRevealScope(null);
    setEnabledOnly(next);
  }

  const refusal = !editor.sessionWritable ? t("loginExpired") : !mutationsAvailable ? t("models.refused")
    : scopedNode?.trustState === "revoked" ? t("nodeScope.revoked") : "";
  const removalLock = !editor.sessionWritable ? t("loginExpired") : !mutationsAvailable ? t("removal.refused")
    : busy || editor.busy || editor.confirming || actions.busy ? t("removal.busy") : "";
  const removalChips = removal ? removal.chip ? [removal.chip] : removal.row.chips : [];

  function confirmRemoval(row: ModelRow, chip: BuddyChip | null, trigger: HTMLButtonElement) {
    removalTrigger.current = trigger;
    setRemovalError(null);
    setRemoval({ row, chip });
  }

  async function remove() {
    if (!removal || removalLock) return;
    const commandId = removal.commandId ?? crypto.randomUUID();
    const buddyIds = removalChips.map(chip => chip.buddy.buddyId);
    setRemoval({ ...removal, commandId });
    setBusy(true); editor.setAuxiliaryBusy(true); setRemovalError(null); setError(""); note.clear();
    try {
      const reply = await api.command("buddy_remove", { commandId, buddyIds }, snapshot.csrfToken);
      const parsed = removalResultSchema.safeParse(reply);
      if (!parsed.success) throw new ApiError("INVALID_RESPONSE", () => liveT("removal.invalidReply"));
      const result = parsed.data;
      editor.dropRemoved(result);
      const row = removal.row;
      const removed = new Set(result.removedBuddyIds);
      const firstRemaining = row.chips.find(chip => !removed.has(chip.buddy.buddyId))?.buddy.buddyId;
      if (selected === row.key) {
        if (!firstRemaining) {
          setSelected(null);
          setChosen(previous => Object.fromEntries(Object.entries(previous).filter(([key]) => key !== row.key)));
          const next: BuddyLocation = { view: "models" };
          handledLocation.current = buddyHash(next);
          onNavigate(next);
        } else if (removed.has(chosen[row.key])) {
          selectBuddy(row.key, firstRemaining);
        }
      }
      const next = await refresh();
      if (next) editor.rebase(next);
      removalTrigger.current = null;
      setRemoval(null);
      note.setTimed(() => result.removedBuddyIds.length === 1 ? liveT("removal.successBuddy")
        : liveT("removal.successModel", { n: result.removedBuddyIds.length }));
    } catch (failure) {
      setRemovalError({ failure });
    } finally {
      setBusy(false); editor.setAuxiliaryBusy(false);
    }
  }

  async function discover() {
    if (busy) return;
    // A refusal is said only while the action would still be refused.
    if (refusal) { setRefused(true); return; }
    setBusy(true); editor.setAuxiliaryBusy(true); setError(""); setRefused(false); note.clear();
    try {
      await api.command("model_catalog_refresh", nodeId ? { nodeId } : {}, snapshot.csrfToken);
      // The program publishes the catalogue itself; this page only reads the
      // snapshot again and moves its draft onto it. It never uploads a buddy.
      const next = await refresh();
      if (next) {
        const added = next.buddies.filter(buddy => !snapshot.buddies.some(known => known.buddyId === buddy.buddyId));
        editor.rebase(next);
        setFresh(previous => new Set([...previous, ...added.map(modelServiceKey)]));
        note.setTimed(() => added.length ? liveT("models.discovered", { n: added.length }) : liveT("models.discoveredNone"));
      }
    } catch (failure) { setError(() => errorText(failure)); }
    finally { setBusy(false); editor.setAuxiliaryBusy(false); }
  }

  const readingActive = showUnavailable && (
    history.loading
    || (history.hasMore && !history.error && autoPages.current < Math.ceil(MAX_HISTORY_BUDDIES / BUDDY_PAGE_SIZE))
  );
  const [reading, setReading] = useState(false);
  useEffect(() => {
    if (!readingActive) { setReading(false); return; }
    const timer = setTimeout(() => setReading(true), 180);
    return () => clearTimeout(timer);
  }, [readingActive]);
  const readFailure = showUnavailable ? history.error : "";
  const guard = refused ? refusal : "";
  const showAutoReveal = autoRevealScope === scopeKey && nodeUnconfigured && !enabledOnly;
  const showUnconfiguredEmpty = !listed.length && enabledOnly && !query.trim() && nodeAvailableModels > 0;
  return <section hidden={hidden} aria-label={t("sections.models")}
    className="view-presence flex min-h-0 flex-1 flex-col bg-background">
      <div data-slot="catalogue-toolbar" className="min-h-12 shrink-0 border-b bg-card px-6 py-2 text-ink2">
        <div data-slot="catalogue-controls" className="mx-auto flex max-w-[1040px] min-w-0 flex-wrap items-center gap-x-4 gap-y-2 sm:gap-x-5">
          <NodeScope nodes={snapshot.executionNodes} value={nodeId} onChange={setNodeScope}
            enabledCountByNode={derivedEnabledCounts} active={active} />
          <Input ref={searchInput} type="search" className="h-8 w-full max-w-full bg-card text-sm text-foreground shadow-none sm:w-[200px]" aria-label={t("models.search")} placeholder={t("models.search")}
            value={query} onChange={event => setQuery(event.target.value)} />
          <div data-slot="catalogue-group" className="flex min-w-0 flex-1 flex-wrap items-center gap-x-6 gap-y-2 sm:min-w-fit">
            <div data-slot="catalogue-filters" className="flex min-w-0 flex-wrap items-center gap-x-3 gap-y-2 text-xs sm:gap-x-5 sm:text-sm">
              <label className="flex items-center gap-2 whitespace-nowrap">
                <Checkbox checked={enabledOnly} onCheckedChange={checked => toggleEnabledOnly(checked === true)} />{t("models.enabledOnly")}
              </label>
              {unavailableCount > 0 && <label className="flex items-center gap-2 whitespace-nowrap">
                <Checkbox checked={showUnavailable} aria-label={multiNode ? t("models.showUnavailable") : `${t("models.showUnavailable")} ${unavailableCount}`}
                  onCheckedChange={checked => setShowUnavailable(checked === true)} />
                {t("models.showUnavailable")}{!multiNode && <span className="text-ink3 tabular-nums">{unavailableCount}</span>}
              </label>}
            </div>
            <div data-slot="catalogue-actions" className="ml-auto flex items-center gap-2">
              <Hint text={refusal || (busy ? t("models.discoverBusy") : undefined)}>
                <Button variant="outline" className="h-7 px-2 text-xs sm:h-8 sm:px-3 sm:text-sm" aria-disabled={busy || !!refusal || undefined} onClick={() => void discover()}>{t("models.discover")}</Button>
              </Hint>
            </div>
          </div>
        </div>
      </div>
      {(showAutoReveal || reading || readFailure || (showUnavailable && history.limitReached) || guard || error || note.text) && <div className="notice-collapse shrink-0"
        data-fading={(!showAutoReveal && !reading && !readFailure && !(showUnavailable && history.limitReached) && !guard && !error && note.fading) || undefined}
        style={!showAutoReveal && !reading && !readFailure && !(showUnavailable && history.limitReached) && !guard && !error && note.fading ? { transitionDuration: `${NOTICE_FADE_MS}ms` } : undefined}>
        <div><div className="border-b px-3 py-2 text-xs sm:px-6"><div className="mx-auto flex max-w-[1040px] flex-wrap items-center gap-x-5 gap-y-1">
          {showAutoReveal && scopedNode && <p data-slot="node-unconfigured-notice" className="flex items-center gap-2 text-ink2" role="status">
            <StateMark kind="idle" />
            <span>{t("models.autoRevealedNode", { node: scopedNode.alias })}</span>
          </p>}
          {reading && <p className="text-ink3" role="status">{t("models.reading")}</p>}
          {readFailure && <p className="flex items-center gap-2.5 text-fail" role="alert">{readFailure}
            <Button variant="outline" size="sm" onClick={history.reload}>{t("models.retry")}</Button></p>}
          {showUnavailable && history.limitReached && <p className="text-ink3">{t("models.limit", { n: MAX_HISTORY_BUDDIES })}</p>}
          {guard && <p className="text-ink2" role="status">{guard}</p>}
          {error && <p className="text-fail" role="alert">{error}</p>}
          {note.text && <p className="text-ink2" role="status">{note.text}</p>}
        </div></div></div>
      </div>}
      {active && actions.scope === "models" && actions.actionNodeId === nodeId && (actions.guard || actions.error || actions.note) && <div data-slot="harness-feedback"
        className="notice-collapse shrink-0" data-fading={(!actions.guard && !actions.error && actions.noteFading) || undefined}
        style={!actions.guard && !actions.error && actions.noteFading ? { transitionDuration: `${NOTICE_FADE_MS}ms` } : undefined}>
        <div><div className="border-b bg-card px-3 py-2 text-xs sm:px-6"><div className="mx-auto flex max-w-[1040px] flex-wrap items-center gap-x-5 gap-y-1">
          {actions.guard && <p role="status">{actions.guard}</p>}
          {actions.error && <p className="flex flex-wrap items-center gap-2 text-fail" role="alert">{actions.error}{actions.retry && <Button variant="outline" size="sm" onClick={() => void actions.run(actions.retry!)}>{t("harness.retry")}</Button>}</p>}
          {actions.note && <p role="status">{actions.note}</p>}
        </div></div></div>
      </div>}
      <ScrollArea key={scopeKey} data-slot="catalog-models" className="min-h-0 min-w-0 flex-1" viewportProps={{ className: "[&>div]:block!" }}>
        <div data-slot="catalog-stage" className={cn("mx-auto max-w-[1040px] space-y-3 p-3 sm:p-6", panel.animated && "panel-enter")}>
          {!listed.length && <div className="px-6 py-10 text-center">
            <p className="font-medium">
              {showUnconfiguredEmpty
                ? (scopedNode ? t("models.empty.unconfiguredNode", { node: scopedNode.alias }) : t("models.empty.unconfigured"))
                : t(data.buddies.length ? "models.empty.filtered" : "models.empty.none")}
            </p>
            <p className="mt-1.5 text-xs text-ink2">
              {showUnconfiguredEmpty
                ? (scopedNode
                  ? t("models.empty.unconfiguredNodeHint", { n: formatNumber(nodeAvailableModels) })
                  : t("models.empty.unconfiguredHint", { n: formatNumber(nodeAvailableModels) }))
                : t(data.buddies.length ? "models.empty.filteredHint" : "models.empty.noneHint")}
            </p>
            {showUnconfiguredEmpty && <Button type="button" variant="outline" size="sm" className="mt-3"
              onClick={() => toggleEnabledOnly(false)}>{t("models.showDisabledAction")}</Button>}
          </div>}
          {sections.flatMap((block, index) => {
            const health = harnesses.find(row => row.harness === block.harness);
            const muted = block.state !== null || (hasPublishedReady && block.enabled === 0);
            const card = <Collapsible asChild key={block.harness} open={!block.folded}
              onOpenChange={open => setFolded(previous => ({ ...previous, [block.harness]: !open }))}>
              <section aria-label={block.name} data-slot="harness-section" data-muted={muted || undefined}
                className={cn("overflow-clip rounded-(--radius-card) border transition-colors duration-150 motion-reduce:transition-none",
                  muted ? "border-line bg-sunk" : "bg-card")}>
                <HarnessHeader block={block} health={health} state={block.state} muted={muted}
                  gate={{ canWrite: !actions.refusal, refusal: actions.refusal, busy: actions.busy }}
                  onRetry={provider => void actions.run({ kind: "retry", harness: block.harness, provider, nodeId })}
                  onNavigate={onNavigate} />
                <CollapsibleContent>
                  {block.models.length > 0 ? block.models.map(row => {
                    const rowCoolingUntil = coolingUntilFor(row);
                    return <Collapsible key={row.key} open={selected === row.key}>
                    <ModelLine showProvider={block.providers.length > 1} row={row}
                      coolingUntil={rowCoolingUntil}
                      harnessState={block.state} data={data} expanded={selected === row.key}
                      onSelect={() => selectModel(row)} onNavigate={onNavigate} />
                    <CollapsibleContent>
                      {active && <ModelDrawer row={row} coolingUntil={rowCoolingUntil}
                        data={data} recorded={recorded} editor={editor} api={api} refresh={refresh}
                        canWrite={mutationsAvailable && editor.sessionWritable && scopedNode?.trustState !== "revoked"}
                        onNavigate={onNavigate} enableLock={enableLock}
                        harnessState={block.state ? `${block.name} ${harnessStateText(block.state, t)}` : undefined}
                        selectedBuddyId={(row.chips.find(chip => chip.buddy.buddyId === chosen[row.key]) ?? row.chips[0]).buddy.buddyId}
                        onSelectBuddy={buddyId => selectBuddy(row.key, buddyId)} removalLock={removalLock}
                        onRemove={(chip, trigger) => confirmRemoval(row, chip, trigger)} />}
                    </CollapsibleContent>
                  </Collapsible>;
                  }) : listed.length > 0 && block.modelCount > 0 && enabledOnly && !query.trim() && <div className="flex flex-wrap items-center justify-between gap-2 border-t px-4 py-3 text-xs text-ink3">
                    <span>{t("models.harnessAllDisabled", { n: formatNumber(block.modelCount) })}</span>
                    <Button type="button" variant="ghost" size="sm" onClick={() => toggleEnabledOnly(false)}>{t("models.showDisabledAction")}</Button>
                  </div>}
                </CollapsibleContent>
              </section>
            </Collapsible>;
            return showHarnessDivider && index === firstLowerIndex
              ? [<div key="__harness-divider__" role="separator" data-slot="harness-divider" className="my-4 border-t border-line2" />, card]
              : [card];
          })}
        </div>
      </ScrollArea>
      <Dialog open={removal !== null} onOpenChange={open => { if (!open && !busy) setRemoval(null); }}>
        {removal && <DialogContent className="max-h-[calc(100dvh-2rem)] overflow-y-auto"
          onCloseAutoFocus={event => {
            event.preventDefault();
            const trigger = removalTrigger.current;
            (trigger?.isConnected ? trigger : searchInput.current)?.focus();
          }}>
          <DialogTitle className="wrap-anywhere">{removal.chip
            ? t("removal.confirmBuddy", { name: modelIdentity(removal.row.modelService), effort: removal.chip.effort })
            : t("removal.confirmModel", { name: modelIdentity(removal.row.modelService), n: removalChips.length })}</DialogTitle>
          <DialogDescription>{t("removal.settings")} {t("removal.history")}</DialogDescription>
          <ul className="space-y-1 text-sm">
            {removalChips.map(({ buddy, effort, preference }) => <li key={buddy.buddyId} className="flex flex-wrap items-baseline gap-x-2">
              <span>{effort}</span><AliasTag alias={buddy.alias} />
              {preference && <span className="text-ink2">{t(`preference.${preference}`)}</span>}
            </li>)}
          </ul>
          {removalError && <RemovalError failure={removalError.failure} />}
          <DialogFooter>
            <Button variant="outline" disabled={busy} onClick={() => setRemoval(null)}>{t("removal.cancel")}</Button>
            <Hint text={removalLock}>
              <Button variant="destructive" aria-disabled={!!removalLock || undefined}
                onClick={() => void remove()}>{t(removal.chip ? "removal.buddy" : "removal.model")}</Button>
            </Hint>
          </DialogFooter>
        </DialogContent>}
      </Dialog>
  </section>;
}

function RemovalError({ failure }: { failure: unknown }) {
  const { t } = useTranslation("buddies");
  const reason = failure instanceof ApiError && ["BUDDY_IN_USE", "BUDDY_NOT_REMOVABLE"].includes(failure.code)
    ? failure.details?.reason : null;
  return <p role="alert" className="wrap-anywhere text-sm text-fail">
    {t("removal.failed")} {isReason(reason) ? <ReasonMessage reason={reason} /> : errorText(failure)}
  </p>;
}
