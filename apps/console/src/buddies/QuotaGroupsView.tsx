import { useEffect, useMemo, useRef, useState, type DragEvent, type HTMLAttributes } from "react";
import { cn } from "cn";
import { ArrowDownToLine, Plus } from "lucide-react";
import { useTranslation } from "react-i18next";
import { z } from "zod";
import { Button } from "@/components/ui/button";
import { Dialog, DialogContent } from "@/components/ui/dialog";
import { ScrollArea } from "@/components/ui/scroll-area";
import { ApiError, errorText, type ConsoleApi } from "../api";
import { modelServiceKey } from "../console-data";
import { formatNumber } from "../i18n/format";
import { nonblankString, type QuotaGroup, type QuotaMember, type Snapshot } from "../types";
import { useCooling } from "./cooling";
import { DEFAULT_QUOTA_LIMIT, QuotaGroupForm, QuotaMoveDialog, type QuotaFields } from "./QuotaDialogs";
import { QuotaGroupPanel, quotaGroupElementId, type QuotaDrag } from "./QuotaGroupPanel";
import type { BuddyLocation } from "./navigation";

const createReply = z.object({ groupId: nonblankString });

type DialogState =
  | { kind: "create"; member?: QuotaMember }
  | { kind: "edit"; group: QuotaGroup }
  | { kind: "move"; source: QuotaDrag };

type Mutation = () => Promise<unknown>;

const modelKey = ({ harness, model }: QuotaMember) => JSON.stringify([harness, model]);

function splitName(member: QuotaMember, groups: QuotaGroup[]): string {
  const names = new Set(groups.map(group => group.name));
  const base = Array.from(`${member.model} · ${member.nodeAlias}`);
  let name = base.slice(0, 256).join("");
  for (let index = 2; names.has(name); index++) {
    const suffix = ` (${index})`;
    name = base.slice(0, 256 - suffix.length).join("") + suffix;
  }
  return name;
}

export function QuotaGroupsView({ snapshot, api, refresh, canWrite, active, location, onNavigate }: {
  snapshot: Snapshot; api: ConsoleApi; refresh: () => Promise<Snapshot | null>;
  canWrite: boolean; active: boolean; location: BuddyLocation; onNavigate: (next: BuddyLocation) => void;
}) {
  const { t } = useTranslation("buddies");
  const { quotaGroups: groups, csrfToken, executionNodes } = snapshot;
  const providersByModel = useMemo(() => {
    const providers = new Map<string, Set<string>>();
    for (const group of groups) for (const member of group.members) {
      const key = modelKey(member);
      const names = providers.get(key) ?? new Set();
      names.add(member.provider);
      providers.set(key, names);
    }
    return providers;
  }, [groups]);
  const cooling = new Set(useCooling(groups).map(group => group.groupId));
  const [dialog, setDialog] = useState<DialogState | null>(null);
  const [drag, setDrag] = useState<QuotaDrag | null>(null);
  const [over, setOver] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const sending = useRef(false);
  const [failure, setFailure] = useState<{ error: unknown; retry: Mutation } | null>(null);
  const newButton = useRef<HTMLButtonElement>(null);
  const trigger = useRef<HTMLButtonElement>(null);
  const handledTarget = useRef<string | null>(null);
  const target = location.target ?? null;
  const disabled = !canWrite || busy;
  const localNodeId = executionNodes.find(node => node.isLocal)?.nodeId;

  useEffect(() => {
    if (!active || !target) { handledTarget.current = null; return; }
    if (handledTarget.current === target) return;
    const element = document.getElementById(quotaGroupElementId(target));
    if (element) {
      element.focus({ preventScroll: true });
      element.scrollIntoView?.({ block: "nearest" });
      handledTarget.current = target;
    }
  }, [active, groups, target]);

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

  function assignment(groupId: string, { nodeId, harness, provider, model }: QuotaMember) {
    return command("quota_group_assign", { groupId, members: [{ nodeId, harness, provider, model }] });
  }

  function create(fields: QuotaFields, member?: QuotaMember): Mutation {
    const createGroup = command("quota_group_create", fields);
    let assign: Mutation | undefined;
    return async () => {
      if (!assign) {
        const reply = createReply.safeParse(await createGroup());
        if (!reply.success) throw new ApiError("INVALID_RESPONSE", t("quota.createReply"));
        if (member) assign = assignment(reply.data.groupId, member);
      }
      await assign?.();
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
    const canDrop = !disabled && drag && key !== drag.group.groupId;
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
        if (!canDrop) return;
        event.preventDefault();
        const { member } = drag;
        endDrag();
        void run(destination === "split"
          ? create({ name: splitName(member, groups), concurrencyLimit: DEFAULT_QUOTA_LIMIT }, member)
          : assignment(destination.groupId, member));
      },
    };
  }

  const feedback = failure && <div className="flex flex-wrap items-center gap-2 text-sm text-fail" role="alert">
    <span className="wrap-anywhere">{t("quota.failed")} {errorText(failure.error)}</span>
    <Button variant="outline" size="sm" disabled={disabled} onClick={() => void run(failure.retry)}>{t("quota.retry")}</Button>
  </div>;
  const formGroup = dialog?.kind === "edit" ? dialog.group : undefined;
  const splitMember = dialog?.kind === "create" ? dialog.member : undefined;
  return <section aria-label={t("sections.quota")} className="relative flex min-h-0 flex-1 flex-col bg-background">
    <div data-slot="quota-toolbar" className="shrink-0 border-b bg-card px-3 py-2 sm:px-6">
      <div className="mx-auto flex max-w-6xl flex-wrap items-center justify-between gap-2">
        <p className="flex flex-wrap gap-x-4 gap-y-1 text-sm text-ink2 tabular-nums" role="status">
          <span>{t("quota.groupCount", { count: groups.length, n: formatNumber(groups.length) })}</span>
          <span>{t("quota.activeCount", { n: formatNumber(groups.reduce((sum, group) => sum + group.active, 0)) })}</span>
          <span className={cooling.size ? "text-hand" : undefined}>{t("quota.coolingCount", { n: formatNumber(cooling.size) })}</span>
        </p>
        <Button ref={newButton} variant="outline" size="sm" disabled={disabled}
          onClick={event => open({ kind: "create" }, event.currentTarget)}><Plus />{t("quota.newGroup")}</Button>
      </div>
      {!dialog && feedback && <div className="mx-auto mt-2 max-w-6xl">{feedback}</div>}
    </div>
    <ScrollArea className="min-h-0 flex-1" viewportProps={{ className: "[&>div]:block!" }}>
      <div className="mx-auto grid max-w-6xl items-start gap-3 p-3 min-[850px]:grid-cols-2 sm:p-6">
        {groups.map(group => <QuotaGroupPanel key={group.groupId} group={group} localNodeId={localNodeId}
          cooling={cooling.has(group.groupId)} disabled={disabled} targeted={target === group.groupId}
          showProvider={member => providersByModel.get(modelKey(member))!.size > 1}
          highlighted={over === group.groupId} dropEvents={dropEvents(group)}
          onEdit={button => open({ kind: "edit", group }, button)}
          onClear={() => void run(command("quota_redetect", { groupId: group.groupId }))}
          onDelete={() => {
            const send = command("quota_group_delete", { groupId: group.groupId });
            void run(async () => { await send(); if (target === group.groupId) onNavigate({ view: "quota" }); });
          }}
          onMove={(member, button) => open({ kind: "move", source: { group, member } }, button)}
          onDragStart={(event: DragEvent, member) => {
            if (disabled) { event.preventDefault(); return; }
            event.dataTransfer.effectAllowed = "move";
            event.dataTransfer.setData("text/plain", modelServiceKey(member));
            setDrag({ group, member });
          }} onDragEnd={endDrag} />)}
        {!groups.length && <p className="px-3 py-8 text-center text-sm text-ink2 min-[850px]:col-span-2">{t("quota.empty")}</p>}
      </div>
    </ScrollArea>
      {drag && drag.group.members.length > 1 && <div {...dropEvents("split")} data-slot="quota-split-target"
        data-drop-active={over === "split" || undefined}
        className={cn("absolute inset-x-3 bottom-3 z-10 mx-auto flex max-w-6xl bg-card items-center justify-center gap-2 border border-dashed border-line2 p-3 shadow-sm text-sm text-ink2",
          over === "split" && "border-live bg-live/8 text-foreground")}>
        <ArrowDownToLine size={14} aria-hidden="true" />{t("quota.dropToSplit")}
      </div>}
    <Dialog open={active && dialog !== null} onOpenChange={value => { if (!value) close(); }}>
      {dialog && <DialogContent {...(dialog.kind !== "move" && !splitMember ? { "aria-describedby": undefined } : {})} className="max-h-[calc(100dvh-2rem)] overflow-y-auto"
        onCloseAutoFocus={event => {
          event.preventDefault();
          (trigger.current?.isConnected ? trigger.current : newButton.current)?.focus();
        }}>
        {dialog.kind === "move" ? <QuotaMoveDialog member={dialog.source.member} feedback={feedback} disabled={disabled}
          targets={groups.filter(group => group.groupId !== dialog.source.group.groupId)}
          onMove={groupId => void run(assignment(groupId, dialog.source.member))}
          onNew={() => open({ kind: "create", member: dialog.source.member })} />
          : <QuotaGroupForm group={formGroup} member={splitMember} feedback={feedback}
            defaultName={splitMember ? splitName(splitMember, groups) : ""} disabled={disabled} onClose={close}
            onSave={fields => void run(formGroup ? command("quota_group_update", {
              groupId: formGroup.groupId,
              ...(fields.name !== formGroup.name ? { name: fields.name } : {}),
              ...(fields.concurrencyLimit !== formGroup.effectiveLimit ? { concurrencyLimit: fields.concurrencyLimit } : {}),
            }) : create(fields, splitMember))} />}
      </DialogContent>}
    </Dialog>
  </section>;
}
