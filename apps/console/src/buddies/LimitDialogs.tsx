import { useId, useMemo, useState, type ReactNode } from "react";
import { Layers } from "lucide-react";
import { useTranslation } from "react-i18next";
import { Button } from "@/components/ui/button";
import { DialogDescription, DialogFooter, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { harnessName } from "../buddy-display";
import { formatNumber } from "../i18n/format";
import type { ConcurrencyGroup, CoolingGroup, ExecutionNode, GroupMember } from "../types";
import { HarnessLogo } from "./HarnessLogo";
import { MemberPicker, type PickerCandidate } from "./MemberPickerDialog";
import { visibleDefaultProviders, visibleSubtitle, type ConcurrencyGroupSummary } from "./limit-model";

export const DEFAULT_CONCURRENCY_LIMIT = 2;
export type ConcurrencyFields = { name: string; concurrencyLimit: number; members?: GroupMember[] };

export function ConcurrencyGroupForm({
  group,
  members,
  defaultName,
  disabled,
  feedback,
  onSave,
  onClose,
}: {
  group?: ConcurrencyGroup;
  members?: readonly GroupMember[];
  defaultName: string;
  disabled: boolean;
  feedback: ReactNode;
  onSave: (fields: ConcurrencyFields) => void;
  onClose: () => void;
}) {
  const { t } = useTranslation("buddies");
  const id = useId();
  const [name, setName] = useState(group?.name ?? defaultName);
  const [limit, setLimit] = useState(String(group?.effectiveLimit ?? DEFAULT_CONCURRENCY_LIMIT));
  const [touched, setTouched] = useState(false);
  const value = Number(limit);
  // The API can store larger integers than a browser can edit exactly. A
  // rename can keep such a stored limit as long as the limit field is untouched.
  const sameLimit = group !== undefined && limit === String(group.effectiveLimit);
  const validLimit = sameLimit || (/^\d+$/.test(limit) && Number.isSafeInteger(value) && value > 0);
  const changed = group === undefined || name.trim() !== group.name || value !== group.effectiveLimit;
  const invalidName = touched && !name.trim();
  const invalidLimit = touched && !validLimit;
  const raised = !sameLimit && validLimit && value > DEFAULT_CONCURRENCY_LIMIT && value > (group?.effectiveLimit ?? DEFAULT_CONCURRENCY_LIMIT);
  const single = members?.length === 1 ? members[0] : undefined;
  return <>
    <DialogTitle>{t(group ? "limits.concurrency.editGroup" : "limits.concurrency.newGroup")}</DialogTitle>
    {members && members.length > 0 && <DialogDescription>
      {single
        ? t("limits.concurrency.createFor", { model: single.model, node: single.nodeAlias })
        : t("limits.concurrency.createForMany", { n: formatNumber(members.length) })}
    </DialogDescription>}
    <form noValidate className="space-y-4" onSubmit={event => {
      event.preventDefault();
      setTouched(true);
      if (!disabled && changed && validLimit && name.trim()) {
        onSave({ name: name.trim(), concurrencyLimit: value, ...(members?.length ? { members: [...members] } : {}) });
      }
    }}>
      <div className="grid gap-1.5">
        <label htmlFor={`${id}-name`} className="text-sm">{t("limits.concurrency.name")}</label>
        <Input id={`${id}-name`} value={name} autoFocus maxLength={256} required disabled={disabled}
          aria-invalid={invalidName || undefined} aria-describedby={invalidName ? `${id}-name-error` : undefined}
          onChange={event => setName(event.target.value)} />
        {invalidName && <p id={`${id}-name-error`} role="alert" className="text-xs text-fail">{t("limits.concurrency.nameRequired")}</p>}
      </div>
      <div className="grid gap-1.5">
        <label htmlFor={`${id}-limit`} className="text-sm">{t("limits.concurrency.limit")}</label>
        <Input id={`${id}-limit`} type="number" min={1} step={1} inputMode="numeric" required value={limit}
          className="w-40" disabled={disabled} aria-invalid={invalidLimit || undefined}
          aria-describedby={invalidLimit || raised ? `${id}-limit-note` : undefined} onChange={event => setLimit(event.target.value)} />
        {invalidLimit && <p id={`${id}-limit-note`} role="alert" className="text-xs text-fail">{t("limits.concurrency.limitInvalid")}</p>}
        {raised && <p id={`${id}-limit-note`} className="border-l-2 border-hand-mark pl-2 text-xs text-hand">{t("limits.concurrency.limitNotice")}</p>}
      </div>
      {feedback}
      <DialogFooter>
        <Button type="button" variant="outline" onClick={onClose}>{t("limits.cancel")}</Button>
        <Button type="submit" disabled={disabled || !changed}>{t(group ? "limits.concurrency.save" : "limits.concurrency.create")}</Button>
      </DialogFooter>
    </form>
  </>;
}

export function ConcurrencyMoveDialog({
  members,
  targets,
  disabled,
  feedback,
  onMove,
  onNew,
}: {
  members: readonly GroupMember[];
  targets: readonly ConcurrencyGroupSummary[];
  disabled: boolean;
  feedback: ReactNode;
  onMove: (groupId: string) => void;
  onNew: () => void;
}) {
  const { t } = useTranslation("buddies");
  const [query, setQuery] = useState("");
  const showSearch = targets.length > 6 || query.length > 0;
  const filtered = useMemo(() => {
    const needle = query.trim().toLowerCase();
    if (!needle) return targets;
    return targets.filter(({ group, title, eyebrow }) =>
      [group.name, title, eyebrow?.provider ?? ""].some(field => field.toLowerCase().includes(needle))
      || group.members.some(item =>
        [item.model, item.harness, harnessName(item.harness), item.provider, item.nodeAlias]
          .some(field => field.toLowerCase().includes(needle))));
  }, [targets, query]);
  const visibleProviders = useMemo(() => visibleDefaultProviders(filtered), [filtered]);
  const single = members.length === 1 ? members[0] : undefined;

  return <>
    <DialogTitle>
      {single ? t("limits.concurrency.moveService") : t("limits.concurrency.moveServices", { n: formatNumber(members.length) })}
    </DialogTitle>
    <DialogDescription>
      {single
        ? t("limits.concurrency.moveFrom", { model: single.model, node: single.nodeAlias })
        : t("limits.concurrency.moveManyHint", { n: formatNumber(members.length) })}
    </DialogDescription>
    {showSearch && <Input type="search" value={query} autoFocus onChange={event => setQuery(event.target.value)}
      aria-label={t("limits.concurrency.searchGroups")} placeholder={t("limits.concurrency.searchGroups")} className="h-8 text-xs shadow-none" />}
    <ul className="max-h-64 divide-y overflow-y-auto border-y">
      {filtered.map(summary => {
        const { group, title, harnesses } = summary;
        const subtitle = visibleSubtitle(summary, visibleProviders);
        return <li key={group.groupId}>
          <Button type="button" variant="ghost" size="sm" className="h-auto w-full justify-between gap-3 rounded-none py-2 text-left"
            disabled={disabled} onClick={() => onMove(group.groupId)}>
            <span className="flex min-w-0 items-center gap-2">
              {harnesses.length > 0
                ? <span className="inline-flex shrink-0 items-center gap-0.5">{harnesses.slice(0, 2).map(harness => <HarnessLogo key={harness} harness={harness} className="size-4" />)}</span>
                : <Layers size={14} aria-hidden="true" className="shrink-0 text-ink3" />}
              <span className="min-w-0 truncate">{title}</span>
              {subtitle && <span className="shrink-0 text-xs font-normal text-ink3">{subtitle}</span>}
            </span>
            <span className="shrink-0 text-xs font-normal text-ink3 tabular-nums">
              {formatNumber(group.active)} / {formatNumber(group.effectiveLimit)}
            </span>
          </Button>
        </li>;
      })}
      {showSearch && !filtered.length && <li className="px-3 py-4 text-center text-xs text-ink3">{t("limits.concurrency.noMatches")}</li>}
      <li>
        <Button type="button" variant="ghost" size="sm" className="w-full justify-start rounded-none text-live transition-colors duration-150 hover:text-live motion-reduce:transition-none"
          disabled={disabled} onClick={onNew}>
          {t("limits.concurrency.newTarget")}
        </Button>
      </li>
    </ul>
    {feedback}
  </>;
}

export function CoolingGroupCreateDialog({
  defaultName,
  initialSelectedKeys,
  candidates,
  localNodeId,
  nodesById,
  showProvider,
  disabled,
  feedback,
  onSave,
  onClose,
}: {
  defaultName: string;
  initialSelectedKeys?: readonly string[];
  candidates: readonly PickerCandidate[];
  localNodeId: string | undefined;
  nodesById: ReadonlyMap<string, ExecutionNode>;
  showProvider: (member: GroupMember) => boolean;
  disabled: boolean;
  feedback: ReactNode;
  onSave: (name: string, members: GroupMember[]) => void;
  onClose: () => void;
}) {
  const { t } = useTranslation("buddies");
  const id = useId();
  const [name, setName] = useState(defaultName);
  const [touched, setTouched] = useState(false);
  const [selected, setSelected] = useState<Set<string>>(() => new Set(initialSelectedKeys ?? []));
  const invalidName = touched && !name.trim();
  const chosenMembers = useMemo(
    () => candidates.filter(item => selected.has(item.key)).map(item => item.member),
    [candidates, selected],
  );

  return <>
    <DialogTitle>{t("limits.cooling.newGroup")}</DialogTitle>
    <DialogDescription>{t("limits.cooling.addMembersHint")}</DialogDescription>
    <form noValidate className="space-y-4" onSubmit={event => {
      event.preventDefault();
      setTouched(true);
      if (!disabled && name.trim()) onSave(name.trim(), chosenMembers);
    }}>
      <div className="grid gap-1.5">
        <label htmlFor={`${id}-name`} className="text-sm">{t("limits.cooling.name")}</label>
        <Input id={`${id}-name`} value={name} autoFocus maxLength={256} required disabled={disabled}
          aria-invalid={invalidName || undefined} aria-describedby={invalidName ? `${id}-name-error` : undefined}
          onChange={event => setName(event.target.value)} />
        {invalidName && <p id={`${id}-name-error`} role="alert" className="text-xs text-fail">{t("limits.cooling.nameRequired")}</p>}
      </div>
      {candidates.length > 0 && <div className="space-y-1.5">
        <p className="text-xs font-medium text-ink2">{t("limits.cooling.initialMembersHeading")}</p>
        <MemberPicker candidates={candidates} selected={selected} onSelectedChange={setSelected}
          localNodeId={localNodeId} nodesById={nodesById} showProvider={showProvider} disabled={disabled} heightClass="h-60" />
      </div>}
      {feedback}
      <DialogFooter className="items-center sm:justify-between">
        <span className="text-xs text-ink3 tabular-nums">
          {chosenMembers.length > 0 ? t("limits.picker.selectedCount", { n: formatNumber(chosenMembers.length) }) : ""}
        </span>
        <div className="flex items-center gap-2">
          <Button type="button" variant="outline" onClick={onClose}>{t("limits.cancel")}</Button>
          <Button type="submit" disabled={disabled}>
            {chosenMembers.length > 0
              ? t("limits.cooling.createWithMembers", { n: formatNumber(chosenMembers.length) })
              : t("limits.cooling.create")}
          </Button>
        </div>
      </DialogFooter>
    </form>
  </>;
}

export function CoolingGroupRenameDialog({
  group,
  disabled,
  feedback,
  onSave,
  onClose,
}: {
  group: CoolingGroup;
  disabled: boolean;
  feedback: ReactNode;
  onSave: (name: string) => void;
  onClose: () => void;
}) {
  const { t } = useTranslation("buddies");
  const id = useId();
  const [name, setName] = useState(group.name);
  const [touched, setTouched] = useState(false);
  const trimmed = name.trim();
  const invalidName = touched && !trimmed;
  const changed = trimmed !== group.name;

  return <>
    <DialogTitle>{t("limits.cooling.editGroup")}</DialogTitle>
    <form noValidate className="space-y-4" onSubmit={event => {
      event.preventDefault();
      setTouched(true);
      if (!disabled && changed && trimmed) onSave(trimmed);
    }}>
      <div className="grid gap-1.5">
        <label htmlFor={`${id}-name`} className="text-sm">{t("limits.cooling.name")}</label>
        <Input id={`${id}-name`} value={name} autoFocus maxLength={256} required disabled={disabled}
          aria-invalid={invalidName || undefined} aria-describedby={invalidName ? `${id}-name-error` : undefined}
          onChange={event => setName(event.target.value)} />
        {invalidName && <p id={`${id}-name-error`} role="alert" className="text-xs text-fail">{t("limits.cooling.nameRequired")}</p>}
      </div>
      {feedback}
      <DialogFooter>
        <Button type="button" variant="outline" onClick={onClose}>{t("limits.cancel")}</Button>
        <Button type="submit" disabled={disabled || !changed}>{t("limits.cooling.save")}</Button>
      </DialogFooter>
    </form>
  </>;
}

export function CoolingGroupDissolveDialog({
  group,
  disabled,
  feedback,
  onConfirm,
  onClose,
}: {
  group: CoolingGroup;
  disabled: boolean;
  feedback: ReactNode;
  onConfirm: () => void;
  onClose: () => void;
}) {
  const { t } = useTranslation("buddies");
  return <>
    <DialogTitle>{t("limits.cooling.dissolveTitle", { name: group.name })}</DialogTitle>
    <DialogDescription>{t("limits.cooling.dissolveDescription", { n: formatNumber(group.members.length) })}</DialogDescription>
    {feedback}
    <DialogFooter>
      <Button type="button" variant="outline" disabled={disabled} onClick={onClose}>{t("limits.cancel")}</Button>
      <Button type="button" variant="destructive" disabled={disabled} onClick={onConfirm}>{t("limits.cooling.dissolveConfirm")}</Button>
    </DialogFooter>
  </>;
}
