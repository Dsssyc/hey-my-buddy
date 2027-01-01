import { confirmingStop, ExecutionIssues } from "./ExecutionIssues";
import { Joined } from "../i18n/Message";
import { BuddyName } from "../components/AliasTag";
import { useTranslation } from "react-i18next";
import { CopyableIdentifier } from "../components/CopyableIdentifier";
import { ReasonMessage } from "../i18n/ReasonMessage";
import { formatDuration } from "../i18n/format";
import { Ask } from "./ask";
import { BasisFold, endingText } from "./facts";
import { Band, Facts, Fold, Section, MomentRange, Pane, PaneTitle } from "./parts";
import { completeBuddyName } from "../buddy-name";
import type { ContentTabs } from "./parts";
import type { Step } from "./steps";
import type { Basis, Context } from "./types";
import { DeliveryEvidence } from "./DeliveryEvidence";
import { Hint } from "@/components/hint";
import { Collapsible, CollapsibleContent, CollapsibleTrigger, Disclosure } from "@/components/ui/collapsible";
import { LiveActivity } from "./LiveActivity";
import { Usage } from "./usage";
import { InputFailureFacts } from "./InputFailureFacts";

/** The turn the span stands for: the compact record holds the newest, the audit all of them. */
function turnOf(ctx: Context, attemptId: string) {
  return ctx.workflow.turns.find(item => item.attemptId === attemptId) ?? ctx.audit?.turns.find(item => item.attemptId === attemptId) ?? null;
}

/** The bounds the turn's buddy was chosen within, where they are recorded. */
function basisOf(ctx: Context, attemptId: string, decisionId: string | null): Basis | null {
  if (decisionId !== null) return ctx.bases[decisionId] ?? null;
  return ctx.workflow.currentTurn?.attemptId === attemptId && ctx.workflow.routing?.decisionId === null ? ctx.workflow.routing.basis : null;
}

/**
 * One turn of the micro task: who ran it and what it cost, then what happened in
 * it and the output it sealed. Reasoning and tool calls belong to the session
 * tab; this overview keeps the inquiries and returned result.
 */
export function TurnPane({ step, ctx, tabs, session }: { step: Step; ctx: Context; tabs?: ContentTabs; session?: boolean }) {
  const { t } = useTranslation("taskDetail");
  const shell = useTranslation("shell").t;
  const span = step.span!;
  const attemptId = span.attemptId ?? "";
  const turn = turnOf(ctx, attemptId);
  const attempt = ctx.view.attempt?.attemptId === attemptId ? ctx.view.attempt : null;
  const result = ctx.audit?.turns.find(item => item.attemptId === attemptId) ?? (ctx.workflow.currentTurn?.attemptId === attemptId ? ctx.workflow.currentTurn : null);
  const index = turn?.turnIndex ?? step.turnIndex;
  const asked = ctx.asked[step.key] ?? [];
  const sealed = ctx.workflow.artifacts.filter(item => item.attemptId === attemptId);
  const fixed = sealed.find(item => item.kind === "result") ?? null;
  const checkout = turn?.checkout ?? ctx.workflow.checkout;
  const directoryTurn = checkout === "none" || checkout === "scratch" || checkout === "macro";
  const access = turn?.access;
  const cwd = ctx.workflow.cwd ?? ctx.view.task.cwd;
  const localFolder = cwd?.trim() && cwd.trim() !== "." && ctx.view.task.lineage?.project?.path !== null ? cwd : null;
  const running = step.outcome === "running";
  const confirming = confirmingStop(attempt);
  const failed = step.outcome === "failed";
  const ending = attempt?.ending;
  const rejectionCode = turn?.providerRejection?.code ?? ending?.rejectionCode ?? null;
  const contentPolicy = rejectionCode === "content-policy";
  const rejected = turn?.state === "rejected" && !contentPolicy;
  const rejectionMessage = turn?.providerRejection?.message ?? ending?.rejectionMessage;
  const inputFailure = turn?.inputFailure ?? result?.inputFailure ?? (attempt ? ctx.view.inputFailure : undefined);
  const unknown = step.outcome === "unknown";
  const expected = turn?.expectedSeconds ?? null;
  const buddy = turn?.buddy ?? span.buddy;
  const earliest = ctx.inquiries?.items[0] ? Date.parse(ctx.inquiries.items[0].createdAt) : null;
  const cut = ctx.inquiries?.more === true && earliest !== null && step.at !== null && step.at < earliest;
  const basis = turn?.routing ? basisOf(ctx, attemptId, turn.routing.decisionId) : null;
  const second = running && attempt?.activity
    ? <span className="inline-flex gap-x-3.5">
      <span>{t("activity.modelTurns", { n: attempt.activity.modelTurns ?? t("unknown") })}</span>
      <span>{t("activity.toolCalls", { n: attempt.activity.toolCalls ?? t("unknown") })}</span>
    </span>
    : <Usage usage={turn?.tokenUsage ?? null} />;
  const notes = [attempt?.releaseReason ? <ReasonMessage reason={attempt.releaseReason} /> : null,
    ending ? endingText({ ...ending, rejectionCode }, t) : rejectionCode ? t(`providerRejection.${rejectionCode}`) : null,
    failed && !contentPolicy && span.error ? span.error : null].filter(Boolean);
  const note = inputFailure && !contentPolicy ? t(`inputFailure.stage.${inputFailure.stage}`)
    : rejected && rejectionCode ? [t(`providerRejection.${rejectionCode}`), t("turn.rerouted")].join(" · ")
    : notes.length ? <Joined items={notes} /> : undefined;
  return <Pane tabs={tabs} footer={running && !confirming ? <LiveActivity footer activity={attempt?.activity ?? null} stuck={attempt?.possiblyStuck === true} nowMs={ctx.nowMs} /> : undefined} title={session ? null :
    <PaneTitle title={t("step.turn", { n: index })}
      state={confirming ? t("state.confirmingStop") : rejected ? t("turn.rejected") : running ? t("state.running") : failed ? t("state.failed") : unknown ? t("state.unknown") : t("state.ended")}
      tone={confirming ? "hand" : running ? "live" : rejected ? "past" : failed ? "fail" : unknown ? "hand" : "past"}
      warnings={attempt?.possiblyStuck ? [shell("reminders.possiblyStuck")] : []}
      note={note || undefined}>
      <MomentRange start={step.at} end={span.endAt} itemKey={step.key} label={t("step.turn", { n: index })}/>
      {expected !== null && <span className="tabular-nums text-ink3">{t("turn.expected", { time: formatDuration(expected * 1000) })}</span>}
      {step.ms !== null && <b className="text-sm font-normal text-foreground tabular-nums">{formatDuration(step.ms, "fine")}</b>}
    </PaneTitle>}>
    <Band role="Worker" identity={buddy ? <BuddyName buddy={buddy}>{completeBuddyName(buddy)}</BuddyName> : <span className="font-sans text-ink3">{t("unrecorded")}</span>}
      end={!turn?.routing ? <span className="text-ink3">{t("origin.unrecorded")}</span>
        : <span>{
          turn.routing.decisionId === null ? t("origin.host")
            : ctx.routing.find(entry => entry.decisionId === turn.routing!.decisionId)?.source === "single-candidate" ? t("origin.single") : null}</span>}
      second={second}
      secondEnd={<span className="inline-flex flex-wrap items-baseline gap-x-1.5">
        {turn?.sessionId ? <CopyableIdentifier value={turn.sessionId} /> : <span>{t("session.unrecorded")}</span>}
        {turn && <span>· {turn.resumeMode === "native-session" ? t("session.resumed") : t("session.fresh")}</span>}
      </span>} />
    <ExecutionIssues attempt={attempt} />
    {contentPolicy && rejectionMessage && <Section name={t("providerMessage")}>
      <p className="whitespace-pre-wrap wrap-anywhere text-sm text-ink2">{rejectionMessage}</p>
    </Section>}
    {directoryTurn && <>
      {access && <Section name={t("delivery.access")}>{access}</Section>}
      <Section name={t("delivery.checkout")}><code>{checkout}</code></Section>
      {checkout === "none" && (localFolder
        ? <><Section name={t("delivery.cwd")}><code>{localFolder}</code></Section>
          {(access === "write" || access === "full") && <Section name={t("delivery.changes")}>
            <Hint delayFocus text={t("delivery.noCopy")}><button type="button" className="text-left text-sm text-foreground outline-none focus-visible:ring-1 focus-visible:ring-ring">{t("delivery.originalFolder")}</button></Hint>
          </Section>}</>
        : <Section name={t("delivery.changes")}>{t("delivery.historicalRemote")}</Section>)}
      {checkout !== "none" && <Section name={t("delivery.changes")}>
        <p>{t(`delivery.${checkout}Workspace`)}</p>
        {checkout === "scratch" && <p className="text-ink2">{t("delivery.scratchSave")}</p>}
      </Section>}
    </>}
    {inputFailure && <Section name={t("inputFailure.name")}><InputFailureFacts failure={inputFailure} /></Section>}
    {asked.length > 0 && <Section name={t("delegation.inquiries")}>
      {cut && <p className="text-xs text-ink3">{t("inquiry.more")}</p>}
      {asked.map(inquiry => <Ask key={inquiry.messageId} inquiry={inquiry} />)}
    </Section>}
    {!directoryTurn && !running && <Section name={t("result.name")}>
      {rejected ? <p className="text-ink2">{t("turn.rerouted")}</p> : result === null || result.summary === null
          ? <p className="text-ink3">{ctx.audit ? t("unrecorded") : t("loading")}</p>
          : <Fold text={result.summary || t("unrecorded")} />}
      {basis && <BasisFold basis={basis} />}
    </Section>}
    {sealed.map(artifact => <DeliveryEvidence key={artifact.artifactId} artifact={artifact} />)}
    {directoryTurn && turn && fixed && <Section name={t("delivery.execution")}><Collapsible>
      <CollapsibleTrigger className="flex items-center gap-2 text-left text-sm"><Disclosure open={false} className="text-ink2 [[data-state=open]>&]:rotate-90"/>{fixed.runId}</CollapsibleTrigger>
      <CollapsibleContent><Facts items={[
        [t("delivery.runId"), fixed.runId!, true], [t("delivery.turnId"), turn.turnId, true],
        [t("delivery.attemptId"), fixed.attemptId, true], [t("delivery.generation"), String(fixed.generation)],
      ]}/></CollapsibleContent>
    </Collapsible></Section>}
    {directoryTurn && !running && <Section name={t("delivery.content")}>
      {result?.summary === null || !result ? <p className="text-ink3">{ctx.audit ? t("unrecorded") : t("loading")}</p> : <Fold text={result.summary || t("unrecorded")} />}
    </Section>}
  </Pane>;
}
