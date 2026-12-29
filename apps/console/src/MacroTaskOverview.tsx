import { useEffect, useMemo, useRef, useState } from "react";
import type { ReactNode } from "react";
import { useTranslation } from "react-i18next";
import type { MacroTaskSummary, MacroTaskTimeline } from "./macro-task-types";
import { Popover, PopoverContent, PopoverTrigger } from "./components/ui/popover";
import { Button } from "./components/ui/button";
import { ScrollingTitle } from "./components/ScrollingTitle";
import { displayTitle } from "./macro-task-display";
import { macroTaskMetrics } from "./macro-task-metrics";
import { usageTotalsLabel } from "./usage-totals";
import { formatDuration, formatList, formatDateTime, formatMoment, formatNumber } from "./i18n/format";
import { StateMark } from "./components/ui/state-mark";
import { CopyableIdentifier } from "./components/CopyableIdentifier";
import { MacroTaskGoal } from "./MacroTaskGoal";
import { MacroRemoteWorkspaces, type RemoteStorageActions } from "./MacroRemoteWorkspaces";
import type { ConsoleApi } from "./api";

type Count = { key: "host" | "review" | "active" | "paused" | "accepted" | "failed" | "ended"; mark: "hand" | "review" | "live" | "paused" | "done" | "fail" | "idle"; value: number };

/** One macro task's title, context, state counts and expandable recorded facts. */
export function MacroTaskOverview({ summary, timeline, loading, stale, active = true, nowMs, readGoals, remoteStorage, onBackToList, listToggle }: {
  readGoals: ConsoleApi["macroTaskGoals"];
  remoteStorage?: RemoteStorageActions;
  summary: MacroTaskSummary | null;
  timeline: MacroTaskTimeline | null;
  loading: boolean;
  stale: boolean;
  active?: boolean;
  nowMs?: number;
  onBackToList: () => void;
  listToggle?: ReactNode;
}) {
  const { t, i18n: { language } } = useTranslation("macroHeader");
  const [statsOpen, setStatsOpen] = useState(false);
  const statsContent = useRef<HTMLDivElement>(null);
  const shown = timeline?.macroTask ?? summary;
  useEffect(() => setStatsOpen(false), [active, shown?.macroTaskId]);
  const metrics = useMemo(() => timeline ? macroTaskMetrics(timeline) : null, [timeline, language]);
  if (!shown) return null;

  const title = displayTitle(shown.titleSource, shown.title);
  const titleText = shown.titleSource === "none" ? t("unnamed") : title.fullText;
  const created = shown.createdAt === null ? null : Date.parse(shown.createdAt);
  const observed = nowMs ?? (timeline ? Date.parse(timeline.observedAt) : Date.now());
  const lastActivity = shown.lastActivityAt === null ? null : Date.parse(shown.lastActivityAt);
  const clock = observed;
  const end = shown.counts.active || shown.counts.host || shown.counts.review ? clock : lastActivity;
  const elapsed = created === null || end === null ? t("unrecorded") : formatDuration(end - created, "minutes");
  const cumulative = metrics && metrics.sumMs !== null && metrics.unionMs !== null && metrics.sumMs !== metrics.unionMs
    ? metrics.sumMs : null;
  const counts: Count[] = [
    { key: "host", mark: "hand", value: shown.counts.host },
    { key: "review", mark: "review", value: shown.counts.review },
    { key: shown.paused ? "paused" : "active", mark: shown.paused ? "paused" : "live", value: shown.counts.active },
    { key: "accepted", mark: "done", value: shown.counts.accepted },
    { key: "failed", mark: "fail", value: shown.counts.failed },
    { key: "ended", mark: "idle", value: shown.counts.ended - shown.counts.accepted - shown.counts.failed },
  ];

  return <header data-slot="macro-overview-header" className="relative flex shrink-0 flex-col gap-2.5 border-b bg-card px-3 py-3 @min-[761px]:grid @min-[761px]:grid-cols-[minmax(0,1fr)_auto] @min-[761px]:items-start @min-[761px]:gap-x-6 @min-[761px]:gap-y-1.5 @min-[761px]:pt-4.5 @min-[761px]:pb-4">
    <div className="min-w-0 flex-1 @min-[761px]:contents">
      <Button type="button" variant="ghost" size="sm" onClick={onBackToList} className="mb-1 -ml-2 hidden @max-[761px]:inline-flex">
        {t("back")}
      </Button>
      <div className="flex min-w-0 items-start gap-3 @min-[761px]:col-start-1 @min-[761px]:row-start-1">
        {listToggle}
        <div className="flex min-w-0 flex-1 items-center gap-1.5">
          <ScrollingTitle as="h2" text={titleText} focusable className="rounded-sm text-lg leading-[1.45] font-semibold tracking-[-0.01em] outline-none focus-visible:ring-[3px] focus-visible:ring-ring/50"/>
          {timeline?.macroTask.goal && <MacroTaskGoal key={shown.macroTaskId} macroTaskId={shown.macroTaskId} goal={timeline.macroTask.goal} readGoals={readGoals} active={active}/>}
        </div>
      </div>
        <dl data-slot="macro-overview-facts" className="mt-1.5 flex flex-wrap items-baseline @min-[761px]:col-span-2 @min-[761px]:row-start-2 @min-[761px]:mt-0 gap-x-5 gap-y-0.5 text-xs leading-5 tabular-nums">
          <div className="flex min-w-0 gap-1.5"><dt className="shrink-0 text-ink3">{t(shown.project ? shown.project.kind === "git" ? "repositoryLabel" : "folderLabel" : "project")}</dt><dd className="min-w-0 wrap-anywhere text-ink">{shown.project?.label ?? t("unrecorded")}</dd></div>
          {shown.kind === "standalone" && <div data-slot="macro-overview-standalone" className="text-ink3">{t("standalone")}</div>}
          {shown.counts.roots === 0 ? <div data-slot="macro-overview-members">{t("members", { n: formatNumber(0) })}</div> : <div className="flex gap-1.5"><dt className="shrink-0 text-ink3">{t("elapsed")}</dt><dd><Popover key={shown.macroTaskId} open={active && statsOpen} onOpenChange={setStatsOpen}>
            <PopoverTrigger asChild><button type="button" className="inline-flex items-center text-left text-ink underline decoration-ink3 decoration-dotted underline-offset-[3px] transition-colors duration-150 hover:text-ink hover:decoration-ink focus-visible:rounded-sm focus-visible:outline-none focus-visible:ring-[3px] focus-visible:ring-ring/50 motion-reduce:transition-none" aria-label={t("statsTitle")}>{elapsed}</button></PopoverTrigger>
            <PopoverContent ref={statsContent} align="start" aria-label={t("statsTitle")} className="w-[34rem] max-w-[calc(100vw-2rem)]"
              onOpenAutoFocus={event => { event.preventDefault(); statsContent.current?.focus(); }}>
              <div data-slot="time-stats-body" className="grid gap-2 wrap-anywhere text-sm">
                <dl data-slot="time-stats-instants" className="flex flex-wrap gap-x-4 gap-y-1 text-xs tabular-nums">
                  <div className="flex gap-1.5"><dt className="text-ink3">{t("started")}</dt><dd>{created === null ? t("unrecorded") : <time dateTime={shown.createdAt!}>{formatDateTime(created)}</time>}</dd></div>
                  <div className="flex gap-1.5"><dt className="text-ink3">{t("lastActivity")}</dt><dd>{lastActivity === null ? t("unrecorded") : <time dateTime={shown.lastActivityAt!}>{formatDateTime(lastActivity)}</time>}</dd></div>
                </dl>
                <h3 className="font-semibold">{t("statsTitle")}</h3>
                {!timeline
                  ? <p className="text-xs text-ink2">{loading ? t("statsLoading") : t("statsMissing")}</p>
                  : <>
                    <dl data-slot="time-stats-values" className="grid grid-cols-[max-content_minmax(0,1fr)] items-baseline gap-x-4 gap-y-1 text-xs tabular-nums">
                      <dt><span className="text-ink3">{t("spanLabel")}</span></dt>
                      <dd>{metrics?.totalSpanMs != null ? formatDuration(metrics.totalSpanMs) : t("unrecorded")}</dd>
                      <dt><span className="text-ink3">{t("executionLabel")}</span></dt>
                      <dd>{metrics?.unionMs != null ? formatDuration(metrics.unionMs) : t("unrecorded")}</dd>
                      {cumulative !== null && <><dt><span className="text-ink3">{t("cumulativeLabel")}</span></dt><dd>{formatDuration(cumulative)}</dd></>}
                    </dl>
                    <p className="text-xs">{t("usage")}{usageTotalsLabel(metrics!.usage)}</p>
                    {metrics!.runningCount > 0 && <p className="text-xs text-ink2">{t("running", { count: metrics!.runningCount, time: formatMoment(Date.parse(timeline.observedAt), clock) })}</p>}
                    {metrics!.unknownEndCount > 0 && <p className="text-xs text-ink2">{t("unknownEnd", { count: metrics!.unknownEndCount })}</p>}
                    {metrics!.limitations.length > 0 && <p data-slot="time-stats-limitations" className="text-xs text-ink2">{t("limitations")}{formatList(metrics!.limitations.map(entry => t(`limitation.${entry.key}`)))}</p>}
                    {stale && <p className="text-xs text-ink2">{t("stale", { time: formatMoment(Date.parse(timeline.observedAt), clock) })}</p>}
                  </>}
              </div>
            </PopoverContent>
          </Popover></dd></div>}
          {timeline && remoteStorage && <MacroRemoteWorkspaces key={shown.macroTaskId}
            macroTaskId={shown.macroTaskId} workspaces={timeline.remoteWorkspaces} actions={remoteStorage} active={active} />}
          {/* The single-line fact owns its line box; the 24px button extends its hit area with negative margins. */}
          <div className="flex h-5 min-w-0 items-baseline gap-1.5"><dt className="shrink-0 text-ink3">{t("identifier")}</dt><dd className="flex min-w-0"><CopyableIdentifier key={shown.macroTaskId} value={shown.macroTaskId}/></dd></div>
        </dl>
    </div>
    <div className="flex min-w-0 shrink-0 items-start gap-4 @min-[761px]:col-start-2 @min-[761px]:row-start-1 @max-[761px]:w-full @max-[761px]:items-center @min-[761px]:gap-10">
      <dl data-slot="macro-overview-counts" className="flex flex-wrap gap-x-4 gap-y-1.5 @max-[761px]:min-w-0 @max-[761px]:flex-1 @min-[761px]:gap-x-5">
        {counts.filter(count => count.value > 0 || count.key === "paused").map(count => <div key={count.key} data-slot={`macro-overview-count-${count.key}`} className="flex flex-col items-start justify-end gap-0.5 whitespace-nowrap @max-[761px]:flex-row @max-[761px]:items-center @max-[761px]:gap-1.5">
          {count.value > 0 && <dd className={`text-lg font-semibold leading-tight tabular-nums @max-[761px]:text-sm ${count.mark === "hand" || count.mark === "review" ? "text-hand" : count.mark === "live" || count.mark === "paused" ? "text-foreground" : count.mark === "fail" ? "text-fail" : "text-ink"} ${count.mark === "live" || count.mark === "paused" && !shown.paused?.shutdownConfirmed ? "state-breathe" : ""}`}>{formatNumber(count.value)}</dd>}
          <dt className="flex items-center gap-1.5 text-xs text-ink2"><StateMark kind={count.mark} breathing={count.mark === "live" || count.mark === "paused" && !shown.paused?.shutdownConfirmed} />{count.key === "paused" ? t(shown.paused!.shutdownConfirmed ? "macroWork.paused" : "macroWork.pausing", { ns: "shell" }) : t(count.key === "host" ? "hostWait" : count.key)}</dt>
        </div>)}
      </dl>
    </div>
  </header>;
}
