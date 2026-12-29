import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { ApiError, errorText, uncertainResponse, type ConsoleApi, type StorageCandidate, type StoragePlan } from "./api";
import { Button } from "./components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogTitle } from "./components/ui/dialog";
import { Popover, PopoverContent, PopoverTrigger } from "./components/ui/popover";
import { formatDateTime, formatNumber } from "./i18n/format";
import type { RemoteWorkspace } from "./macro-task-types";
import { byteText, reasonText } from "./settings/storage-display";

type Confirmation = { workspace: RemoteWorkspace; candidate: StorageCandidate; planId: string; expiresAt: string };
export type RemoteClearReceipt = Confirmation & { commandId: string; phase: "applying" | "incomplete" | "unknown" };
export type RemoteStorageActions = {
  api: Pick<ConsoleApi, "storagePlan" | "storageApply">;
  csrfToken: string;
  canWrite: boolean;
  receipt?: RemoteClearReceipt;
  onReceipt: (receipt: RemoteClearReceipt | undefined) => void;
  refreshTimeline: () => void;
};

function matchesWorkspace(candidate: StorageCandidate, workspace: RemoteWorkspace, macroTaskId: string) {
  return candidate.category === "remote-workspaces" && candidate.workspaceId === workspace.workspaceId
    && candidate.nodeId === workspace.nodeId && candidate.macroTaskId === macroTaskId;
}

function expired(plan: { expiresAt: string }) {
  return Date.now() >= Date.parse(plan.expiresAt);
}

function Measurement({ candidate }: { candidate?: StorageCandidate }) {
  const { t } = useTranslation("settingsStorage");
  return <div className="space-y-1 text-xs text-ink2">
    <p>{candidate?.missingAtPath ? <>{t("missingAtPath")} · {byteText(0)}</>
      : candidate?.bytes != null ? byteText(candidate.bytes) : t("notMeasured")}</p>
    {candidate?.measuredAt && <p>{t("remote.measuredAt", { time: formatDateTime(Date.parse(candidate.measuredAt)) })}</p>}
    {candidate?.neverDispatched && <p>{t("remote.neverDispatched")}</p>}
    {!!candidate?.reasons.length && <ul>{candidate.reasons.map(reason => <li key={reason}>{reasonText(reason)}</li>)}</ul>}
  </div>;
}

export function MacroRemoteWorkspaces({ macroTaskId, workspaces, actions, active }: {
  macroTaskId: string; workspaces: RemoteWorkspace[]; actions: RemoteStorageActions; active: boolean;
}) {
  const { t } = useTranslation("settingsStorage");
  const { api, csrfToken, canWrite, receipt, onReceipt, refreshTimeline } = actions;
  const [open, setOpen] = useState(false);
  const [plan, setPlan] = useState<StoragePlan>();
  const [measuring, setMeasuring] = useState(false);
  const [confirmation, setConfirmation] = useState<Confirmation>();
  const [problem, setProblem] = useState<{ reasons: string[] } | { failure: unknown }>();
  const [confirmExpired, setConfirmExpired] = useState(false);
  const trigger = useRef<HTMLButtonElement>(null);
  const cancel = useRef<HTMLButtonElement>(null);
  const inFlight = useRef(false);
  const applying = receipt?.phase === "applying";

  useEffect(() => {
    if (!active) { setOpen(false); setConfirmation(undefined); }
  }, [active]);
  useEffect(() => {
    if (!confirmation) return;
    setConfirmExpired(expired(confirmation));
    const timer = setTimeout(() => setConfirmExpired(true), Math.max(0, Date.parse(confirmation.expiresAt) - Date.now()));
    return () => clearTimeout(timer);
  }, [confirmation]);

  async function measure(workspace?: RemoteWorkspace) {
    if (inFlight.current || receipt) return;
    inFlight.current = true;
    setMeasuring(true);
    setProblem(undefined);
    try {
      const next = await api.storagePlan(csrfToken, { macroTaskId, ...(workspace && { nodeId: workspace.nodeId }) });
      if (!workspace) { setPlan(next); return; }
      const candidate = next.candidates.find(item => matchesWorkspace(item, workspace, macroTaskId));
      if (next.candidates.length === 1 && candidate?.eligible && !expired(next)) {
        setConfirmation({ workspace, candidate, planId: next.planId, expiresAt: next.expiresAt });
      } else {
        setPlan(undefined);
        setProblem({ reasons: candidate?.reasons.length ? candidate.reasons : ["workspace-changed-replan"] });
      }
    } catch (failure) {
      setPlan(undefined);
      setProblem({ failure });
    } finally {
      inFlight.current = false;
      setMeasuring(false);
    }
  }

  function prepare(workspace: RemoteWorkspace, candidate: StorageCandidate) {
    if (!canWrite || inFlight.current || receipt || !plan) return;
    if (workspaces.length === 1 && plan.candidates.length === 1 && !expired(plan)) {
      setProblem(undefined);
      setConfirmation({ workspace, candidate, planId: plan.planId, expiresAt: plan.expiresAt });
    } else void measure(workspace);
  }

  async function apply(request: Confirmation, replay?: RemoteClearReceipt) {
    if (!canWrite || inFlight.current || applying) return;
    if (!replay && expired(request)) { setConfirmExpired(true); return; }
    inFlight.current = true;
    const commandId = replay?.commandId ?? crypto.randomUUID();
    onReceipt({ ...request, commandId, phase: "applying" });
    setProblem(undefined);
    try {
      const result = await api.storageApply(request.planId, commandId, csrfToken);
      const { workspaceId, nodeId } = request.workspace;
      const [removed] = result.removed;
      const [skipped] = result.skipped;
      const outcome = removed ?? skipped;
      if (result.removed.length + result.skipped.length !== 1 || outcome?.workspaceId !== workspaceId
          || outcome.nodeId !== nodeId || outcome.macroTaskId !== macroTaskId) {
        throw new ApiError("INVALID_RESPONSE", t("remote.invalidReceipt"));
      }
      setConfirmation(undefined);
      setPlan(undefined);
      onReceipt(undefined);
      if (removed) refreshTimeline();
      else setProblem({ reasons: skipped!.reasons.length ? skipped!.reasons : ["workspace-changed-replan"] });
    } catch (failure) {
      if (failure instanceof ApiError && failure.code === "STORAGE_INCOMPLETE") {
        onReceipt({ ...request, commandId, phase: "incomplete" });
      } else if (uncertainResponse(failure) || (replay && !(failure instanceof ApiError && failure.code === "PLAN_EXPIRED"))) {
        onReceipt({ ...request, commandId, phase: replay?.phase === "incomplete" ? "incomplete" : "unknown" });
        setProblem({ failure });
      } else {
        onReceipt(undefined);
        setConfirmation(undefined);
        setPlan(undefined);
        setProblem({ failure });
      }
    } finally {
      inFlight.current = false;
    }
  }

  if (!workspaces.length && !receipt) return null;
  const feedback = problem && ("reasons" in problem
    ? problem.reasons.map(reason => reasonText(reason)).join(" · ")
    : problem.failure instanceof ApiError && problem.failure.code === "PLAN_EXPIRED"
      ? t("expiredHint")
      : problem.failure instanceof ApiError ? reasonText(problem.failure.code, errorText(problem.failure)) : errorText(problem.failure));
  const current = confirmation ?? receipt;
  const retryPhase = receipt?.phase === "unknown" || receipt?.phase === "incomplete" ? receipt.phase : null;
  const receiptStatus = receipt && <div className="space-y-2 text-xs">
    <p role="status">{receipt.workspace.nodeAlias} · {t(retryPhase ?? "applying")}</p>
    {retryPhase && <Button type="button" variant="outline" size="sm" disabled={!canWrite}
      onClick={() => void apply(receipt, receipt)}>{t("replay")}</Button>}
  </div>;
  const dismiss = () => {
    if (applying) return;
    setConfirmation(undefined);
  };

  return <div className="min-w-0">
    <dt className="sr-only">{t("remote.heading")}</dt>
    <dd>
      {workspaces.length ? <Popover open={active && open} onOpenChange={next => {
        setOpen(next);
        if (next && !receipt) void measure();
      }}>
        <PopoverTrigger asChild><button ref={trigger} type="button" className="text-left text-ink underline decoration-ink3 decoration-dotted underline-offset-[3px] hover:decoration-ink focus-visible:rounded-sm focus-visible:outline-none focus-visible:ring-[3px] focus-visible:ring-ring/50">
          {t("remote.heading")} · {formatNumber(workspaces.length)}
        </button></PopoverTrigger>
        <PopoverContent align="start" aria-label={t("remote.heading")} className="grid w-[26rem] max-w-[calc(100vw-2rem)] gap-3 text-sm" onInteractOutside={event => {
          if (confirmation) event.preventDefault();
        }}>
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h3 className="font-semibold">{t("remote.heading")}</h3>
            <Button type="button" variant="outline" size="sm" disabled={measuring || !!receipt} onClick={() => void measure()}>{t("remote.remeasure")}</Button>
          </div>
          {measuring && <p role="status" className="text-xs text-ink2">{t("remote.measuring")}</p>}
          {feedback && <p role="alert" className="text-xs text-fail">{feedback}</p>}
          {receiptStatus}
          <ul className="max-h-[min(56vh,24rem)] divide-y overflow-auto">
            {workspaces.map(workspace => {
              const candidate = plan?.candidates.find(item => matchesWorkspace(item, workspace, macroTaskId));
              return <li key={workspace.workspaceId} className="space-y-1.5 py-2">
                <div className="flex flex-wrap items-baseline justify-between gap-x-2">
                  <strong className="min-w-0 wrap-anywhere font-medium">{workspace.nodeAlias}</strong>
                  <span className="text-xs text-ink3">{t(`remote.state.${candidate?.state === "clearing" ? "clearing" : workspace.state}`)}</span>
                </div>
                <Measurement candidate={candidate} />
                {candidate?.eligible && <Button type="button" size="sm" variant="outline"
                  disabled={!canWrite || measuring || !!receipt} onClick={() => prepare(workspace, candidate)}>{t("remote.clear")}</Button>}
              </li>;
            })}
          </ul>
        </PopoverContent>
      </Popover> : receiptStatus}
    </dd>
    <Dialog open={active && !!confirmation} onOpenChange={next => { if (!next) dismiss(); }}>
      {current && <DialogContent className="sm:max-w-md" onOpenAutoFocus={event => { event.preventDefault(); cancel.current?.focus(); }}
        onCloseAutoFocus={event => { event.preventDefault(); trigger.current?.focus(); }}>
        <DialogTitle>{t("remote.clear")}</DialogTitle>
        <DialogDescription className="text-ink2">{t("remote.keepHistory")}</DialogDescription>
        <div className="space-y-2 text-sm">
          <p className="wrap-anywhere font-medium">{current.workspace.nodeAlias}</p>
          <Measurement candidate={current.candidate} />
          {!current.candidate.measuredAt && <p className="text-xs text-ink2">{t("remote.measurementUnrecorded")}</p>}
          <p className="font-medium">{t("remote.deleteAddedFiles")}</p>
          {receipt && <p role="status" className="text-xs text-ink2">{t(retryPhase ?? "applying")}</p>}
          {receipt && feedback && <p role="alert" className="text-xs text-fail">{feedback}</p>}
          {confirmExpired && !receipt && <p role="alert" className="text-xs text-fail">{t("expiredHint")}</p>}
        </div>
        <DialogFooter>
          <Button ref={cancel} variant="outline" disabled={applying} onClick={dismiss}>{t(receipt ? "remote.close" : "cancel")}</Button>
          {confirmExpired && !receipt
            ? <Button onClick={() => { dismiss(); void measure(); }}>{t("remote.remeasure")}</Button>
            : <Button variant={receipt ? "outline" : "destructive"} disabled={!canWrite || applying}
                onClick={() => void apply(current, receipt)}>{t(receipt ? "replay" : "remote.confirm")}</Button>}
        </DialogFooter>
      </DialogContent>}
    </Dialog>
  </div>;
}
