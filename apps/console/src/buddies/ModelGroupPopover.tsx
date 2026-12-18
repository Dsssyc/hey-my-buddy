import { useId, useMemo, useRef, useState } from "react";
import { cn } from "cn";
import { Check, ChevronDown, Layers, Plus, Split } from "lucide-react";
import { useTranslation } from "react-i18next";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Popover, PopoverContent, PopoverTrigger } from "@/components/ui/popover";
import { ScrollArea } from "@/components/ui/scroll-area";
import { StateMark } from "@/components/ui/state-mark";
import { errorText, type ConsoleApi } from "../api";
import { harnessName } from "../buddy-display";
import { formatNumber } from "../i18n/format";
import type { ConcurrencyGroup, CoolingGroup, GroupMember, Snapshot } from "../types";
import { HarnessLogo } from "./HarnessLogo";
import { useCooling } from "./cooling";
import { ConcurrencyUsage, CoolingTime } from "./LimitUsage";
import {
  compareConcurrencySummaries,
  compareCoolingSummaries,
  describeConcurrencyGroup,
  describeCoolingGroup,
  memberPayload,
  splitName,
  visibleDefaultProviders,
  visibleSubtitle,
} from "./limit-model";
import { buddyHash, type BuddyLocation } from "./navigation";

const DEFAULT_CONCURRENCY_LIMIT = 2;

function groupCommand(api: ConsoleApi, csrfToken: string, operation: string, params: Record<string, unknown>) {
  return api.command(operation, { ...params, requestId: crypto.randomUUID() }, csrfToken);
}

function InlineConcurrencyLimit({ group, disabled, onSave }: {
  group: ConcurrencyGroup; disabled: boolean; onSave: (limit: number | null) => Promise<boolean>;
}) {
  const { t } = useTranslation("buddies");
  const id = useId();
  const [draft, setDraft] = useState<string | null>(null);
  const value = draft ?? (group.limit === null ? "" : String(group.limit));
  const limit = value === "" ? null : Number(value);
  const valid = limit === null || (/^\d+$/.test(value) && Number.isSafeInteger(limit) && limit > 0);
  const dirty = limit !== group.limit;
  return <form className="flex flex-wrap items-center gap-1.5" onSubmit={async event => {
    event.preventDefault();
    if (valid && dirty && await onSave(limit)) setDraft(null);
  }}>
    <label htmlFor={id} className="text-ink3">{t("limits.inline.limit")}</label>
    <Input id={id} type="number" min={1} step={1} inputMode="numeric" value={value}
      className="h-7 w-16 bg-card px-2 text-sm shadow-none tabular-nums"
      placeholder={String(group.effectiveLimit)} disabled={disabled}
      aria-invalid={!valid || undefined} aria-description={t("limits.inline.defaultLimit")}
      onChange={event => setDraft(event.target.value)} />
    <Button type="submit" variant="outline" size="sm" className="h-7 px-2 text-xs"
      disabled={disabled || !valid || !dirty}>{t("limits.inline.saveLimit")}</Button>
  </form>;
}

/**
 * In-place Concurrency Group & Cooling Group controls inside ModelDrawer:
 * lets the user inspect, switch, split, or clear cooling without leaving Models.
 */
export function ModelGroupControls({
  member,
  concurrencyGroup,
  coolingGroup,
  coolingUntil,
  snapshot,
  api,
  refresh,
  canWrite,
  onNavigate,
}: {
  member: GroupMember;
  concurrencyGroup: ConcurrencyGroup | undefined;
  coolingGroup: CoolingGroup | undefined;
  coolingUntil: string | null;
  snapshot: Snapshot;
  api: ConsoleApi;
  refresh: () => Promise<Snapshot | null>;
  canWrite: boolean;
  onNavigate: (location: BuddyLocation) => void;
}) {
  const { t } = useTranslation("buddies");
  const [concurrencyOpen, setConcurrencyOpen] = useState(false);
  const [coolingOpen, setCoolingOpen] = useState(false);
  const [concurrencyQuery, setConcurrencyQuery] = useState("");
  const [coolingQuery, setCoolingQuery] = useState("");
  const [creatingCooling, setCreatingCooling] = useState(false);
  const [newCoolingName, setNewCoolingName] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [limitError, setLimitError] = useState("");
  const sending = useRef(false);
  const navigating = useRef(false);

  const concurrencySummaries = useMemo(
    () => snapshot.concurrencyGroups.map(describeConcurrencyGroup).sort(compareConcurrencySummaries),
    [snapshot.concurrencyGroups],
  );
  const currentConcurrencySummary = useMemo(
    () => concurrencyGroup ? concurrencySummaries.find(item => item.group.groupId === concurrencyGroup.groupId) : undefined,
    [concurrencyGroup, concurrencySummaries],
  );
  const filteredConcurrency = useMemo(() => {
    const needle = concurrencyQuery.trim().toLowerCase();
    const visible = needle
      ? concurrencySummaries.filter(summary => (
        [summary.title, summary.group.name, summary.eyebrow?.provider ?? ""].some(field => field.toLowerCase().includes(needle))
        || summary.group.members.some(item => [item.model, item.harness, harnessName(item.harness), item.provider, item.nodeAlias]
          .some(field => field.toLowerCase().includes(needle)))
      ))
      : concurrencySummaries.filter(summary => summary.isVisibleWhenEnabledOnly || summary.group.groupId === concurrencyGroup?.groupId);
    return visible;
  }, [concurrencyGroup?.groupId, concurrencyQuery, concurrencySummaries]);
  const visibleConcurrencyProviders = useMemo(() => visibleDefaultProviders(filteredConcurrency), [filteredConcurrency]);

  const activeCooling = useCooling(snapshot.coolingGroups);
  const activeCoolingIds = useMemo(
    () => new Set(activeCooling.map(group => group.groupId)),
    [activeCooling],
  );
  const coolingSummaries = useMemo(
    () => snapshot.coolingGroups.map(group => describeCoolingGroup(group, activeCoolingIds)).sort(compareCoolingSummaries),
    [activeCoolingIds, snapshot.coolingGroups],
  );
  const filteredCooling = useMemo(() => {
    const needle = coolingQuery.trim().toLowerCase();
    if (!needle) return coolingSummaries;
    return coolingSummaries.filter(({ group }) => (
      group.name.toLowerCase().includes(needle)
      || group.members.some(item => [item.model, item.harness, harnessName(item.harness), item.provider, item.nodeAlias]
        .some(field => field.toLowerCase().includes(needle)))
    ));
  }, [coolingQuery, coolingSummaries]);

  async function mutate(run: () => Promise<unknown>, onSuccess?: () => void, report = setError) {
    if (!canWrite || sending.current) return false;
    sending.current = true;
    setBusy(true);
    report("");
    try {
      await run();
      await refresh();
      onSuccess?.();
      return true;
    } catch (failure) {
      report(errorText(failure));
      return false;
    } finally {
      sending.current = false;
      setBusy(false);
    }
  }

  const disabled = !canWrite || busy;
  const payload = memberPayload(member);

  return <div data-slot="model-group-controls" className="flex flex-wrap items-center gap-x-6 gap-y-2">
    {concurrencyGroup && <div className="flex flex-wrap items-center gap-2 text-xs">
      <span className="text-ink3">{t("limits.inline.concurrencyLabel")}</span>
      <Popover open={concurrencyOpen} onOpenChange={next => {
        setConcurrencyOpen(next);
        if (!next) { setConcurrencyQuery(""); setError(""); }
      }}>
        <PopoverTrigger asChild>
          <button type="button" data-slot="model-concurrency-trigger" aria-label={t("limits.inline.switchConcurrency")}
            className="inline-flex h-7 max-w-64 items-center gap-1.5 border border-line bg-card px-2 text-xs text-foreground outline-none transition-colors duration-150 hover:border-line2 focus-visible:ring-2 focus-visible:ring-ring motion-reduce:transition-none">
            <span className="min-w-0 truncate font-medium">{currentConcurrencySummary?.title ?? concurrencyGroup.name}</span>
            <ChevronDown size={12} aria-hidden="true" className="shrink-0 text-ink3" />
          </button>
        </PopoverTrigger>
        <PopoverContent align="start" className="w-72 p-0"
          onCloseAutoFocus={event => {
            if (navigating.current) { event.preventDefault(); navigating.current = false; }
          }}>
          <div className="space-y-2 border-b p-2.5">
            <div className="space-y-0.5">
              <p className="text-xs font-medium text-foreground">{t("limits.inline.switchConcurrency")}</p>
              <p className="text-xs text-ink3">{t("limits.inline.concurrencyHint")}</p>
            </div>
            {(concurrencySummaries.length > 5 || concurrencyQuery) && <Input type="search" value={concurrencyQuery}
              onChange={event => setConcurrencyQuery(event.target.value)}
              aria-label={t("limits.inline.searchConcurrency")} placeholder={t("limits.inline.searchConcurrency")}
              className="h-7 text-xs shadow-none" />}
          </div>
          <ScrollArea className="max-h-56" viewportProps={{ className: "max-h-56 [&>div]:block!" }}>
            <ul className="divide-y">
              {filteredConcurrency.map(summary => {
                const current = summary.group.groupId === concurrencyGroup.groupId;
                const subtitle = visibleSubtitle(summary, visibleConcurrencyProviders);
                return <li key={summary.group.groupId}>
                  <button type="button" disabled={disabled || current}
                    onClick={() => void mutate(
                      () => groupCommand(api, snapshot.csrfToken, "concurrency_group_assign", { groupId: summary.group.groupId, members: [payload] }),
                      () => setConcurrencyOpen(false),
                    )}
                    className={cn(
                      "flex w-full items-center gap-2 px-2.5 py-1.5 text-left text-xs transition-colors duration-150 outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-inset motion-reduce:transition-none",
                      current ? "bg-selected-row font-medium text-foreground" : "text-ink2 transition-colors duration-150 hover:bg-sunk hover:text-foreground motion-reduce:transition-none",
                    )}>
                    <span className="flex size-3.5 shrink-0 items-center justify-center">
                      {current ? <Check size={12} aria-hidden="true" /> : summary.harnesses[0]
                        ? <HarnessLogo harness={summary.harnesses[0]} className="size-3.5" />
                        : <Layers size={12} aria-hidden="true" className="text-ink3" />}
                    </span>
                    <span className="min-w-0 flex-1 truncate">
                      {summary.title}
                      {subtitle && <span className="ml-1 font-normal text-ink3">{subtitle}</span>}
                    </span>
                    <span className="shrink-0 text-ink3 tabular-nums">
                      {formatNumber(summary.group.active)}/{formatNumber(summary.group.effectiveLimit)}
                    </span>
                  </button>
                </li>;
              })}
              {!filteredConcurrency.length && <li className="px-3 py-4 text-center text-xs text-ink3">{t("limits.concurrency.noMatches")}</li>}
            </ul>
          </ScrollArea>
          {error && <p role="alert" className="border-t px-2.5 py-1.5 text-xs text-fail">{error}</p>}
          <div className="flex flex-col border-t">
            {concurrencyGroup.members.length > 1 && <button type="button" disabled={disabled}
              onClick={() => void mutate(
                () => groupCommand(api, snapshot.csrfToken, "concurrency_group_create", {
                  name: splitName(member, snapshot.concurrencyGroups),
                  concurrencyLimit: DEFAULT_CONCURRENCY_LIMIT,
                  members: [payload],
                }),
                () => setConcurrencyOpen(false),
              )}
              className="flex w-full items-center gap-1.5 px-2.5 py-2 text-left text-xs text-live transition-colors duration-150 hover:bg-sunk disabled:opacity-50 motion-reduce:transition-none">
              <Split size={12} aria-hidden="true" />
              {t("limits.inline.splitToNew")}
            </button>}
            <a href={buddyHash({ view: "limits", limitSection: "concurrency", target: concurrencyGroup.groupId })}
              onClick={event => {
                if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
                event.preventDefault();
                navigating.current = true;
                setConcurrencyOpen(false);
                onNavigate({ view: "limits", limitSection: "concurrency", target: concurrencyGroup.groupId });
              }}
              className="border-t px-2.5 py-1.5 text-xs text-ink2 transition-colors duration-150 hover:bg-sunk hover:text-foreground motion-reduce:transition-none">
              {t("limits.inline.manageAll")}
            </a>
          </div>
        </PopoverContent>
      </Popover>
      <ConcurrencyUsage group={concurrencyGroup} className="w-10" />
      {concurrencyGroup.members.length > 1 && <span className="text-ink3">{t("limits.shared", { n: formatNumber(concurrencyGroup.members.length) })}</span>}
      <InlineConcurrencyLimit key={concurrencyGroup.groupId} group={concurrencyGroup} disabled={disabled}
        onSave={limit => mutate(() => groupCommand(api, snapshot.csrfToken, "concurrency_group_update", {
          groupId: concurrencyGroup.groupId, concurrencyLimit: limit,
        }), undefined, setLimitError)} />
      {limitError && <p role="alert" className="basis-full text-fail">{limitError}</p>}
    </div>}

    <div className="flex flex-wrap items-center gap-2 text-xs">
      <span className="text-ink3">{t("limits.inline.coolingLabel")}</span>
      <Popover open={coolingOpen} onOpenChange={next => {
        setCoolingOpen(next);
        if (!next) { setCoolingQuery(""); setCreatingCooling(false); setNewCoolingName(""); setError(""); }
      }}>
        <PopoverTrigger asChild>
          <button type="button" data-slot="model-cooling-trigger" aria-label={t("limits.inline.switchCooling")}
            className="inline-flex h-7 max-w-64 items-center gap-1.5 border border-line bg-card px-2 text-xs text-foreground outline-none transition-colors duration-150 hover:border-line2 focus-visible:ring-2 focus-visible:ring-ring motion-reduce:transition-none">
            {coolingUntil && <StateMark kind="hand" />}
            <span className={cn("min-w-0 truncate", coolingGroup ? "font-medium" : "text-ink2")}>
              {coolingGroup ? coolingGroup.name : t("limits.standalone")}
            </span>
            <ChevronDown size={12} aria-hidden="true" className="shrink-0 text-ink3" />
          </button>
        </PopoverTrigger>
        <PopoverContent align="start" className="w-72 p-0"
          onCloseAutoFocus={event => {
            if (navigating.current) { event.preventDefault(); navigating.current = false; }
          }}>
          <div className="space-y-2 border-b p-2.5">
            <div className="space-y-0.5">
              <p className="text-xs font-medium text-foreground">{t("limits.inline.switchCooling")}</p>
              <p className="text-xs text-ink3">{t("limits.inline.coolingHint")}</p>
            </div>
            {(coolingSummaries.length > 5 || coolingQuery) && <Input type="search" value={coolingQuery}
              onChange={event => setCoolingQuery(event.target.value)}
              aria-label={t("limits.inline.searchCooling")} placeholder={t("limits.inline.searchCooling")}
              className="h-7 text-xs shadow-none" />}
          </div>
          <ScrollArea className="max-h-56" viewportProps={{ className: "max-h-56 [&>div]:block!" }}>
            <ul className="divide-y">
              <li>
                <button type="button" disabled={disabled || !coolingGroup}
                  onClick={() => void mutate(
                    () => groupCommand(api, snapshot.csrfToken, "cooling_group_assign", { groupId: null, members: [payload] }),
                    () => setCoolingOpen(false),
                  )}
                  className={cn(
                    "flex w-full items-center gap-2 px-2.5 py-1.5 text-left text-xs transition-colors duration-150 outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-inset motion-reduce:transition-none",
                    !coolingGroup ? "bg-selected-row font-medium text-foreground" : "text-ink2 transition-colors duration-150 hover:bg-sunk hover:text-foreground motion-reduce:transition-none",
                  )}>
                  <span className="flex size-3.5 shrink-0 items-center justify-center">
                    {!coolingGroup && <Check size={12} aria-hidden="true" />}
                  </span>
                  <span className="min-w-0 flex-1">
                    <span className="block truncate">{t("limits.standalone")}</span>
                    <span className="block text-xs font-normal text-ink3">{t("limits.inline.standaloneHint")}</span>
                  </span>
                </button>
              </li>
              {filteredCooling.map(({ group, isCooling }) => {
                const current = coolingGroup?.groupId === group.groupId;
                return <li key={group.groupId}>
                  <button type="button" disabled={disabled || current}
                    onClick={() => void mutate(
                      () => groupCommand(api, snapshot.csrfToken, "cooling_group_assign", { groupId: group.groupId, members: [payload] }),
                      () => setCoolingOpen(false),
                    )}
                    className={cn(
                      "flex w-full items-center gap-2 px-2.5 py-1.5 text-left text-xs transition-colors duration-150 outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-inset motion-reduce:transition-none",
                      current ? "bg-selected-row font-medium text-foreground" : "text-ink2 transition-colors duration-150 hover:bg-sunk hover:text-foreground motion-reduce:transition-none",
                    )}>
                    <span className="flex size-3.5 shrink-0 items-center justify-center">
                      {current ? <Check size={12} aria-hidden="true" /> : isCooling ? <StateMark kind="hand" /> : null}
                    </span>
                    <span className="min-w-0 flex-1 truncate">{group.name}</span>
                    <span className="shrink-0 text-ink3 tabular-nums">{formatNumber(group.members.length)}</span>
                  </button>
                </li>;
              })}
            </ul>
          </ScrollArea>
          {error && <p role="alert" className="border-t px-2.5 py-1.5 text-xs text-fail">{error}</p>}
          <div className="border-t">
            {creatingCooling ? <form className="flex items-center gap-1.5 p-2" onSubmit={event => {
              event.preventDefault();
              const trimmed = newCoolingName.trim();
              if (!trimmed || disabled) return;
              void mutate(
                () => groupCommand(api, snapshot.csrfToken, "cooling_group_create", { name: trimmed, members: [payload] }),
                () => { setCreatingCooling(false); setNewCoolingName(""); setCoolingOpen(false); },
              );
            }}>
              <Input value={newCoolingName} autoFocus maxLength={256} disabled={disabled}
                placeholder={t("limits.inline.createCoolingPlaceholder")}
                aria-label={t("limits.inline.createCoolingPlaceholder")}
                onChange={event => setNewCoolingName(event.target.value)}
                className="h-7 flex-1 text-xs shadow-none" />
              <Button type="submit" size="sm" className="h-7 px-2 text-xs" disabled={disabled || !newCoolingName.trim()}>
                {t("limits.inline.createAndJoin")}
              </Button>
            </form> : <button type="button" disabled={disabled}
              onClick={() => setCreatingCooling(true)}
              className="flex w-full items-center gap-1.5 px-2.5 py-2 text-left text-xs text-live transition-colors duration-150 hover:bg-sunk disabled:opacity-50 motion-reduce:transition-none">
              <Plus size={12} aria-hidden="true" />
              {t("limits.inline.createCoolingAndJoin")}
            </button>}
            <a href={buddyHash({ view: "limits", limitSection: "cooling", ...(coolingGroup ? { target: coolingGroup.groupId } : {}) })}
              onClick={event => {
                if (event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
                event.preventDefault();
                navigating.current = true;
                setCoolingOpen(false);
                onNavigate({ view: "limits", limitSection: "cooling", ...(coolingGroup ? { target: coolingGroup.groupId } : {}) });
              }}
              className="block border-t px-2.5 py-1.5 text-xs text-ink2 transition-colors duration-150 hover:bg-sunk hover:text-foreground motion-reduce:transition-none">
              {t("limits.inline.manageAll")}
            </a>
          </div>
        </PopoverContent>
      </Popover>
      {coolingUntil && <>
        <CoolingTime until={coolingUntil} />
        {canWrite && <Button type="button" variant="outline" size="sm" className="h-6 px-2 text-xs" disabled={disabled}
          onClick={() => void mutate(() => groupCommand(
            api,
            snapshot.csrfToken,
            "cooling_clear",
            coolingGroup ? { groupId: coolingGroup.groupId } : payload,
          ))}>
          {t("limits.clearCooling")}
        </Button>}
      </>}
    </div>
  </div>;
}
