import { useId, useState, type ReactNode } from "react";
import { useTranslation } from "react-i18next";
import { Button } from "@/components/ui/button";
import { DialogDescription, DialogFooter, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import type { QuotaGroup, QuotaMember } from "../types";

export const DEFAULT_QUOTA_LIMIT = 2;
export type QuotaFields = { name: string; concurrencyLimit: number };

export function QuotaGroupForm({ group, member, defaultName, disabled, feedback, onSave, onClose }: {
  group?: QuotaGroup; member?: QuotaMember; defaultName: string; disabled: boolean; feedback: ReactNode;
  onSave: (fields: QuotaFields) => void; onClose: () => void;
}) {
  const { t } = useTranslation("buddies");
  const id = useId();
  const [name, setName] = useState(group?.name ?? defaultName);
  const [limit, setLimit] = useState(String(group?.effectiveLimit ?? DEFAULT_QUOTA_LIMIT));
  const [touched, setTouched] = useState(false);
  const value = Number(limit);
  // The API can store larger integers than a browser can edit exactly. A
  // rename can keep such a stored limit as long as the limit field is untouched.
  const sameLimit = group !== undefined && limit === String(group.effectiveLimit);
  const validLimit = sameLimit || (/^\d+$/.test(limit) && Number.isSafeInteger(value) && value > 0);
  const changed = group === undefined || name.trim() !== group.name || value !== group.effectiveLimit;
  const invalidName = touched && !name.trim();
  const invalidLimit = touched && !validLimit;
  const raised = !sameLimit && validLimit && value > DEFAULT_QUOTA_LIMIT && value > (group?.effectiveLimit ?? DEFAULT_QUOTA_LIMIT);
  return <>
    <DialogTitle>{t(group ? "quota.editGroup" : "quota.newGroup")}</DialogTitle>
    {member && <DialogDescription>{t("quota.createFor", { model: member.model, node: member.nodeAlias })}</DialogDescription>}
    <form noValidate className="space-y-4" onSubmit={event => {
      event.preventDefault();
      setTouched(true);
      if (!disabled && changed && validLimit && name.trim()) onSave({ name: name.trim(), concurrencyLimit: value });
    }}>
      <div className="grid gap-1.5">
        <label htmlFor={`${id}-name`} className="text-sm">{t("quota.name")}</label>
        <Input id={`${id}-name`} value={name} autoFocus maxLength={256} required disabled={disabled}
          aria-invalid={invalidName || undefined} aria-describedby={invalidName ? `${id}-name-error` : undefined}
          onChange={event => setName(event.target.value)} />
        {invalidName && <p id={`${id}-name-error`} role="alert" className="text-xs text-fail">{t("quota.nameRequired")}</p>}
      </div>
      <div className="grid gap-1.5">
        <label htmlFor={`${id}-limit`} className="text-sm">{t("quota.limit")}</label>
        <Input id={`${id}-limit`} type="number" min={1} step={1} inputMode="numeric" required value={limit}
          className="w-40" disabled={disabled} aria-invalid={invalidLimit || undefined}
          aria-describedby={invalidLimit || raised ? `${id}-limit-note` : undefined} onChange={event => setLimit(event.target.value)} />
        {invalidLimit && <p id={`${id}-limit-note`} role="alert" className="text-xs text-fail">{t("quota.limitInvalid")}</p>}
        {raised && <p id={`${id}-limit-note`} className="border-l-2 border-hand-mark pl-2 text-xs text-hand">{t("quota.limitNotice")}</p>}
      </div>
      {feedback}
      <DialogFooter>
        <Button type="button" variant="outline" onClick={onClose}>{t("quota.cancel")}</Button>
        <Button type="submit" disabled={disabled || !changed}>{t(group ? "quota.save" : "quota.create")}</Button>
      </DialogFooter>
    </form>
  </>;
}

export function QuotaMoveDialog({ member, targets, disabled, feedback, onMove, onNew }: {
  member: QuotaMember; targets: QuotaGroup[]; disabled: boolean; feedback: ReactNode;
  onMove: (groupId: string) => void; onNew: () => void;
}) {
  const { t } = useTranslation("buddies");
  return <>
    <DialogTitle>{t("quota.moveService")}</DialogTitle>
    <DialogDescription>{t("quota.moveFrom", { model: member.model, node: member.nodeAlias })}</DialogDescription>
    <ul className="max-h-64 divide-y overflow-y-auto border-y">
      {targets.map(group => <li key={group.groupId}>
        <Button variant="ghost" size="sm" className="w-full justify-start rounded-none"
          disabled={disabled} onClick={() => onMove(group.groupId)}>{group.name}</Button>
      </li>)}
      <li><Button variant="ghost" size="sm" className="w-full justify-start rounded-none" disabled={disabled} onClick={onNew}>{t("quota.newTarget")}</Button></li>
    </ul>
    {feedback}
  </>;
}
