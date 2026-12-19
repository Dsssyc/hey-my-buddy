import { ReasonMessage } from "../i18n/ReasonMessage";
import { useTranslation } from "react-i18next";
import type { ReactNode } from "react";
import { useContext } from "react";
import { Section } from "./parts";
import { actorText } from "../actor";
import { Facts, Fold, Moment, Pane, PaneTitle } from "./parts";
import { DeliveryEvidence, IntegrationEvidence } from "./DeliveryEvidence";
import type { Step } from "./steps";
import type { Context } from "./types";
import { DetailItem, DetailLinks } from "./linking";
import { eventDetails, eventName } from "../macro-task-display";

const FINAL_KINDS = ["output", "resolved-output", "result"];

/**
 * The end of a micro task: the output it was accepted on and the evidence that
 * it was integrated, the review that sent it back, and, for a terminal
 * cancellation, the cancellation that closed it, which never counts as
 * acceptance. Only exceptions are written: a stop that is not confirmed, or an
 * ending that was not the normal one.
 */
export function AcceptancePane({ step, ctx }: { step: Step; ctx: Context }) {
  const { t } = useTranslation("taskDetail");
  const links = useContext(DetailLinks)!;
  const { view, workflow, row } = ctx;
  const { task } = view;
  const unrecorded = t("unrecorded");
  const artifact = workflow.artifacts.find(item => item.artifactId === workflow.finalArtifactId && FINAL_KINDS.includes(item.kind)) ?? null;
  const integration = artifact ? workflow.integrations.find(item => item.artifactId === artifact.artifactId && ["verified", "not-required"].includes(item.state)) ?? null : null;
  const cancellation = workflow.cancellation;
  const accepted = !!(row?.acceptedAt ?? task.acceptedAt);
  const rejectedAt = row?.reviewRejectedAt ?? task.reviewRejectedAt;
  const rejection = row?.reviewRejectionNote ?? task.reviewRejectionNote;
  const settledAt = row?.acceptedAt ?? task.acceptedAt ?? rejectedAt ?? cancellation?.createdAt ?? null;
  const ending = view.attempt?.ending ?? null;
  const unconfirmed = workflow.shutdown && (!workflow.shutdown.selfConfirmed || workflow.shutdown.unconfirmedCount > 0);
  const state = step.pending ? t("wait.acceptance") : accepted ? t("state.accepted") : rejectedAt && !accepted ? t("acceptance.rejected") : t("state.ended");
  const keyFor = (kind: string, when: string | null | undefined) => {
    const event = step.events.find(event => event.kind === kind && (kind === "integrate"
      ? event.integrationId === integration?.integrationId : when && Date.parse(event.at) === Date.parse(when)));
    return event ? `event:${event.seq}` : undefined;
  };
  const actor = !accepted && !rejectedAt ? cancellation?.actor : step.events.find(event => event.kind === (accepted ? "accept" : "reject"))?.actor;
  const acceptanceKey = keyFor("accept", row?.acceptedAt ?? task.acceptedAt);
  const integrationKey = keyFor("integrate", integration?.createdAt);
  const rejectionKey = keyFor("reject", rejectedAt);
  const cancellationKey = keyFor("cancel", cancellation?.createdAt);
  const shown = new Set([acceptanceKey, artifact ? integrationKey : undefined, rejectedAt ? rejectionKey : undefined, cancellation ? cancellationKey : undefined]);
  const otherEvents = step.events.filter(event => links.items.has(`event:${event.seq}`) && !shown.has(`event:${event.seq}`));
  return <Pane title={
    <DetailItem itemKey={acceptanceKey} label={t("step.acceptance")} frame="edge">
    <PaneTitle title={t("step.acceptance")} state={state} tone={step.pending ? "hand" : "past"}>
      {actor && <span>{actorText(actor)}</span>}
      {settledAt && <Moment at={settledAt} itemKey={accepted ? acceptanceKey : rejectedAt ? rejectionKey : cancellationKey} label={t("step.acceptance")} />}
    </PaneTitle>
    </DetailItem>}>
    {otherEvents.map(event => <DetailItem key={event.seq} itemKey={`event:${event.seq}`} label={eventName(event)} frame="edge" className="flex flex-wrap items-baseline gap-x-3.5 gap-y-1 border-b px-6 py-3 text-xs text-ink2">
      <span>{eventName(event)}</span><Moment at={event.at} itemKey={`event:${event.seq}`} label={eventName(event)}/>
      {eventDetails(event) && <span className="min-w-0 wrap-anywhere">{eventDetails(event)}</span>}
    </DetailItem>)}
    {artifact && <DeliveryEvidence artifact={artifact}/>}
    {artifact && <DetailItem itemKey={integrationKey} label={t("acceptance.integration")} frame="edge">
      <IntegrationEvidence integration={integration}/>
    </DetailItem>}
    {accepted && view.acceptanceNote && <Section name={t("delivery.reviewNote")}><Fold text={view.acceptanceNote} /></Section>}
    {rejectedAt && <DetailItem itemKey={rejectionKey} label={t("acceptance.rejection")} frame="edge" className="border-b last:border-b-0"><Section name={t("acceptance.rejection")}>
      <Facts items={[
        ...(rejectedAt !== settledAt ? [[t("acceptance.recordedAt"), <Moment key="at" at={rejectedAt} itemKey={rejectionKey} label={t("acceptance.rejection")} />] as [string, ReactNode]] : []),
        [t("acceptance.note"), rejection ? <Fold key="note" text={rejection} /> : unrecorded],
      ]} />
    </Section></DetailItem>}
    {cancellation && <DetailItem itemKey={cancellationKey} label={t("acceptance.cancellation")} frame="edge" className="border-b last:border-b-0"><Section name={t("acceptance.cancellation")}>
      <div className="space-y-3">
        <Facts items={[
          [t("acceptance.outcome"), `${t(`acceptance.status.${cancellation.executionStatus}`, { defaultValue: cancellation.executionStatus })} · ${t("acceptance.notCounted")}`],
          ...(cancellation.attemptId ? [[t("acceptance.attempt"), cancellation.attemptId, true] as [string, string, boolean]] : []),
          ...(cancellation.artifactId ? [[t("acceptance.artifactRef"), cancellation.artifactId, true] as [string, string, boolean]] : []),
        ]} />
        <Fold text={cancellation.reason ? "" : cancellation.note ?? unrecorded}>{cancellation.reason && <ReasonMessage reason={cancellation.reason} />}</Fold>
      </div>
    </Section></DetailItem>}
    {(unconfirmed || ending?.cause) && <Section name={t("acceptance.exception")}>
      <ul className="space-y-1.5">
        {unconfirmed && <li className="text-hand">{t("acceptance.unconfirmed", { n: workflow.shutdown!.unconfirmedCount })}</li>}
        {ending?.cause && <li>{t("ending.cause", { cause: t(`termination.${ending.cause}`, { defaultValue: ending.cause }) })}</li>}
      </ul>
    </Section>}
  </Pane>;
}
