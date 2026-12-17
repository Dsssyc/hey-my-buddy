import { useId, useMemo, useState, type ReactNode } from "react";
import { cn } from "cn";
import { Layers } from "lucide-react";
import { useTranslation } from "react-i18next";
import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { DialogDescription, DialogFooter, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { ScrollArea } from "@/components/ui/scroll-area";
import { StateMark } from "@/components/ui/state-mark";
import { harnessName } from "../buddy-display";
import { modelServiceKey } from "../console-data";
import { formatNumber } from "../i18n/format";
import type { QuotaGroup, QuotaMember } from "../types";
import { HarnessLogo } from "./HarnessLogo";
import { visibleDefaultProviders, visibleSubtitle, type QuotaGroupSummary } from "./quota-model";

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
  member: QuotaMember; targets: QuotaGroupSummary[]; disabled: boolean; feedback: ReactNode;
  onMove: (groupId: string) => void; onNew: () => void;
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

  return <>
    <DialogTitle>{t("quota.moveService")}</DialogTitle>
    <DialogDescription>{t("quota.moveFrom", { model: member.model, node: member.nodeAlias })}</DialogDescription>
    {showSearch && <Input type="search" value={query} autoFocus onChange={event => setQuery(event.target.value)}
      aria-label={t("quota.searchGroups")} placeholder={t("quota.searchGroups")} className="h-8 text-xs shadow-none" />}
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
      {showSearch && !filtered.length && <li className="px-3 py-4 text-center text-xs text-ink3">{t("quota.noMatches")}</li>}
      <li><Button type="button" variant="ghost" size="sm" className="w-full justify-start rounded-none text-live transition-colors duration-150 hover:text-live motion-reduce:transition-none" disabled={disabled} onClick={onNew}>{t("quota.newTarget")}</Button></li>
    </ul>
    {feedback}
  </>;
}

export function QuotaAddMembersDialog({
  group, summaries, localNodeId, showProvider, disabled, feedback, onAdd, onClose,
}: {
  group: QuotaGroup; summaries: QuotaGroupSummary[]; localNodeId: string | undefined;
  showProvider: (member: QuotaMember) => boolean;
  disabled: boolean; feedback: ReactNode;
  onAdd: (members: QuotaMember[]) => void; onClose: () => void;
}) {
  const { t } = useTranslation("buddies");
  const targetSummary = summaries.find(item => item.group.groupId === group.groupId);
  const candidates = useMemo(() => {
    const items: { key: string; member: QuotaMember; sourceSummary: QuotaGroupSummary }[] = [];
    for (const sourceSummary of summaries) {
      if (sourceSummary.group.groupId === group.groupId) continue;
      for (const member of sourceSummary.group.members) {
        items.push({ key: modelServiceKey(member), member, sourceSummary });
      }
    }
    items.sort((a, b) => {
      const aEnabled = Number(a.member.enabledEffortCount > 0);
      const bEnabled = Number(b.member.enabledEffortCount > 0);
      if (bEnabled !== aEnabled) return bEnabled - aEnabled;
      const byHarness = a.member.harness.localeCompare(b.member.harness);
      if (byHarness !== 0) return byHarness;
      const byModel = a.member.model.localeCompare(b.member.model);
      if (byModel !== 0) return byModel;
      return a.member.nodeAlias.localeCompare(b.member.nodeAlias);
    });
    return items;
  }, [group.groupId, summaries]);

  const hasEnabled = candidates.some(item => item.member.enabledEffortCount > 0);
  const hasDisabled = candidates.some(item => item.member.enabledEffortCount === 0);
  const [showDisabled, setShowDisabled] = useState(!hasEnabled);
  const [query, setQuery] = useState("");
  const [selected, setSelected] = useState<Set<string>>(() => new Set());
  const effectiveShowDisabled = !hasEnabled || showDisabled;

  const eligible = useMemo(() => (
    effectiveShowDisabled ? candidates : candidates.filter(({ member }) => member.enabledEffortCount > 0)
  ), [candidates, effectiveShowDisabled]);

  const visible = useMemo(() => {
    const needle = query.trim().toLowerCase();
    if (!needle) return eligible;
    return eligible.filter(({ member, sourceSummary }) => (
      [member.harness, harnessName(member.harness), member.provider, member.model, member.nodeAlias, sourceSummary.title, sourceSummary.group.name]
        .some(field => field.toLowerCase().includes(needle))
    ));
  }, [eligible, query]);

  function toggle(key: string) {
    setSelected(previous => {
      const next = new Set(previous);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  }

  const chosenMembers = eligible.filter(item => selected.has(item.key)).map(item => item.member);

  return <>
    <DialogTitle>{t("quota.group.addMembersTitle", { name: targetSummary?.title ?? group.name })}</DialogTitle>
    <DialogDescription>{t("quota.group.addMembersHint")}</DialogDescription>
    <div className="space-y-2.5">
      <div className="flex flex-wrap items-center gap-3">
        <Input type="search" value={query} autoFocus onChange={event => setQuery(event.target.value)}
          aria-label={t("quota.group.addSearch")} placeholder={t("quota.group.addSearch")}
          className="h-8 min-w-44 flex-1 text-xs shadow-none" />
        {hasEnabled && hasDisabled && <label className="flex items-center gap-2 text-xs whitespace-nowrap text-ink2">
          <Checkbox checked={showDisabled} onCheckedChange={checked => setShowDisabled(checked === true)} />
          {t("quota.group.addShowDisabled")}
        </label>}
      </div>
      <ScrollArea className="h-72 border-y" viewportProps={{ className: "h-72 [&>div]:block!" }}>
        {visible.length > 0 ? <ul className="divide-y">
          {visible.map(({ key, member, sourceSummary }) => {
            const isLocal = member.nodeId === localNodeId;
            const checked = selected.has(key);
            return <li key={key}>
              <label className={cn("flex cursor-pointer items-center gap-2.5 px-2.5 py-2 text-xs transition-colors duration-150 hover:bg-sunk motion-reduce:transition-none",
                checked && "bg-selected-row")}>
                <Checkbox checked={checked} disabled={disabled} onCheckedChange={() => toggle(key)} />
                <HarnessLogo harness={member.harness} className="size-4" />
                <span className="min-w-0 flex-1">
                  <span className="block truncate font-medium text-foreground">{member.model}</span>
                  <span className="mt-0.5 flex flex-wrap items-center gap-x-2 gap-y-0.5 text-xs text-ink2">
                    <span className={cn("border-l pl-1.5", isLocal ? "border-line2" : "border-live text-live")}>{member.nodeAlias}</span>
                    <span>{harnessName(member.harness)}</span>
                    {showProvider(member) && <span className="wrap-anywhere">{member.provider}</span>}
                    <span className="inline-flex items-center gap-1">
                      <StateMark kind={member.enabledEffortCount ? "live" : "idle"} />
                      {member.enabledEffortCount > 0 ? t("quota.enabled", { n: formatNumber(member.enabledEffortCount) }) : t("quota.disabledMember")}
                    </span>
                  </span>
                </span>
                <span className="max-w-36 shrink-0 truncate text-xs text-ink3">
                  {t("quota.group.currentGroup", { name: sourceSummary.title })}
                </span>
              </label>
            </li>;
          })}
        </ul> : <p className="px-3 py-8 text-center text-xs text-ink3">{t(candidates.length ? "quota.noMatches" : "quota.group.addEmpty")}</p>}
      </ScrollArea>
    </div>
    {feedback}
    <DialogFooter>
      <Button type="button" variant="outline" onClick={onClose}>{t("quota.cancel")}</Button>
      <Button type="button" disabled={disabled || chosenMembers.length === 0}
        onClick={() => onAdd(chosenMembers)}>
        {t("quota.group.addSubmit", { n: formatNumber(chosenMembers.length) })}
      </Button>
    </DialogFooter>
  </>;
}
