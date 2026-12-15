import { confirmingStop, ExecutionIssues } from "./ExecutionIssues";
import { BuddyName, BuddyIdentityName, accessibleBuddyName, useBuddies } from "../components/AliasTag";
import { useTranslation } from "react-i18next";
import { ReasonMessage } from "../i18n/ReasonMessage";
import { Message } from "../i18n/Message";
import { formatDuration } from "../i18n/format";
import { Hint } from "@/components/hint";
import { BasisFold } from "./facts";
import { Band, Fold, Section, MomentRange, Pane, PaneTitle } from "./parts";
import { completeBuddyName } from "../buddy-name";
import { parseTokenUsage } from "./parse";
import type { ContentTabs } from "./parts";
import type { Step } from "./steps";
import type { Context } from "./types";
import { Usage } from "./usage";

/**
 * One route: the Router that was asked, how, what it chose and why. The facts
 * are the span's own, so that two routes of one decision do not read alike; the
 * decision's record adds only which Router was asked and how the choice was made.
 * The list of candidates is not here: knowing who chose and why is what the
 * reader needs, and the list says nothing more. What the record lacks is said to
 * be unrecorded.
 */
export function RoutingPane({ step, ctx, tabs, session }: { step: Step; ctx: Context; tabs?: ContentTabs; session?: boolean }) {
  const { t } = useTranslation("taskDetail");
  const buddies = useBuddies();
  const span = step.span!;
  const entry = ctx.routing.find(item => item.decisionId === span.decisionId) ?? null;
  const preferred = buddies.find(buddy => buddy.buddyId === entry?.exploration.preferredBuddyId);
  const basis = entry ? ctx.bases[entry.decisionId] ?? null : null;
  const unrecorded = t("unrecorded");
  // The program chose without asking a Router: there is no Router to name and no mode to speak of.
  const notCalled = entry?.source === "single-candidate" || entry?.source === "no-candidate";
  const mode = span.routing?.routingMode ?? null;
  const usage = span.routing?.usage ?? null;
  const attempt = ctx.view.attempt?.attemptId === span.attemptId ? ctx.view.attempt : null;
  const running = step.outcome === "running";
  const failed = step.outcome === "failed";
  const state = confirmingStop(attempt) ? t("state.confirmingStop") : running ? t("state.running") : failed ? t("state.failed") : step.outcome === "unknown" ? t("state.unknown")
    : step.outcome === "abstention" ? t("routing.abstained") : t("state.ended");
  return <Pane tabs={tabs} title={session ? null :
    <PaneTitle title={t("step.routing")} state={state} tone={confirmingStop(attempt) ? "hand" : running ? "live" : failed ? "fail" : step.outcome === "unknown" ? "hand" : "past"} note={failed && span.error ? span.error : undefined}>
      <MomentRange start={step.at} end={span.endAt} itemKey={step.key} label={t("step.routing")}/>
      {step.ms !== null && <b className="text-sm font-normal text-foreground tabular-nums">{formatDuration(step.ms, "fine")}</b>}
    </PaneTitle>}>
    <Band role={entry?.routerIndex != null && !notCalled ? t("routing.routerPosition", { n: entry.routerIndex + 1 }) : "Router"} identity={notCalled ? undefined : entry?.routerBuddy ? <BuddyName buddy={entry.routerBuddy}>{completeBuddyName(entry.routerBuddy)}</BuddyName> : <span className="font-sans text-ink3">{unrecorded}</span>}
      end={notCalled ? t("routing.notCalled") : mode ? t(`routing.mode.${mode}`) : unrecorded}
      second={<span className="inline-flex flex-wrap gap-x-3.5">
        <Usage usage={parseTokenUsage(span.tokenUsage)} />
        <span>{t("routing.elapsed", { time: usage?.elapsedMs != null ? formatDuration(usage.elapsedMs, "fine") : t("unknown") })}</span>
        <span>{t("routing.toolCalls", { n: usage?.toolCalls ?? t("unknown") })}</span>
      </span>} />
    <ExecutionIssues attempt={attempt} />
    <Section name={t("routing.chosen")}><div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
      <span className="font-mono text-xs"><BuddyName buddy={span.routing?.selectedBuddy}>{completeBuddyName(span.routing?.selectedBuddy) ?? unrecorded}</BuddyName></span>
      {entry?.exploration.quota && entry.exploration.reselected && <Hint text={<Message ns="taskDetail" id="routing.preferredBuddy" values={{ buddy: <BuddyIdentityName buddy={preferred} empty={unrecorded} /> }} />} description={t("routing.preferredBuddy", { buddy: accessibleBuddyName(completeBuddyName(preferred), preferred) ?? unrecorded })}>
        <span tabIndex={0} className="border border-border px-1.5 py-0.5 text-xs text-ink2 focus-visible:outline focus-visible:outline-ring">{t("routing.exploration")}</span>
      </Hint>}
    </div></Section>
    <Section name={t("routing.reason")}>
      <Fold text={span.routing?.note ?? (span.routing?.reason ? "" : unrecorded)}>{span.routing?.reason && <div><ReasonMessage reason={span.routing.reason} /></div>}</Fold>
      {basis && <BasisFold basis={basis} />}
    </Section>
    {entry?.taskType !== undefined && <>
      <Section name={t("routing.domainNode")}>{entry.domainNodeId === null ? t("routing.unclassified") : entry.domainNodeName ?? entry.domainNodeId ?? unrecorded}</Section>
      <Section name={t("routing.taskType")}>{t(`routing.taskTypes.${entry.taskType}`)}</Section>
    </>}
    {entry?.source && entry.source !== "model-selection" && <Section name={t("routing.source")}>{t(`routing.sources.${entry.source}`, { defaultValue: entry.source })}</Section>}
  </Pane>;
}
