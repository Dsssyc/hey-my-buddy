import { ReasonMessages } from "../i18n/ReasonMessage";
import { BuddyName } from "../components/AliasTag";
import { cn } from "cn";
import { useTranslation } from "react-i18next";
import { ChevronDownIcon } from "lucide-react";
import { Hint } from "@/components/hint";
import { CollapsibleTrigger } from "@/components/ui/collapsible";
import { UnsavedMark } from "@/components/ui/state-mark";
import { modelServiceKey } from "../console-data";
import type { ConsoleView } from "../types";
import { modelIdentity, reasonTexts, pendingHint } from "./models";
import type { ModelRow } from "./models";
import type { BuddyLocation } from "./navigation";
import { ModelQuota } from "./QuotaUsage";

/** The drawer trigger and its quota group share one model row. */
export function ModelLine({ row, cooling, harnessState, data, expanded, onSelect, onNavigate, showProvider }: {
  showProvider: boolean; row: ModelRow; cooling: boolean; harnessState: string | null; data: ConsoleView; expanded: boolean;
  onSelect: () => void; onNavigate: (location: BuddyLocation) => void;
}) {
  const { t } = useTranslation("buddies");
  const member = row.modelService.buddies[0];
  const enabled = row.chips.filter(chip => chip.buddy.enabled);
  const changed = row.chips.some(chip => chip.unsaved)
    || !!data.modelCorrespondenceChanges?.some(entry => modelServiceKey(entry) === row.key);
  const modelId = data.modelCorrespondences.find(entry => modelServiceKey(entry) === row.key)?.modelId;
  const noProfile = enabled.length > 0 && !data.models.find(model => model.modelId === modelId)?.profile;
  return <div data-slot="model-row" className={cn("grid border-t transition-colors duration-150 motion-reduce:transition-none",
    row.quotaGroup && "sm:grid-cols-[minmax(0,1fr)_minmax(8rem,26%)]", expanded && "bg-past-wash")}>
    <CollapsibleTrigger asChild>
      <button type="button" aria-label={modelIdentity(row.modelService)} aria-description={enabled.length > 0 ? t("models.enabled") : undefined} onClick={onSelect}
        className={cn("grid min-h-10 w-full cursor-pointer grid-cols-[20px_minmax(0,1fr)_max-content] items-center gap-x-2 gap-y-1 px-3 py-2 text-left outline-none transition-colors duration-150 aria-[expanded=true]:bg-transparent aria-[expanded=true]:transition-none focus-visible:ring-2 focus-visible:ring-ring motion-reduce:transition-none sm:grid-cols-[20px_minmax(0,1fr)_minmax(0,1.5fr)_max-content] sm:px-4", row.fresh && "row-fresh")}>
        {enabled.length > 0 ? <Hint text={noProfile ? t("models.noProfile") : undefined}><span data-slot="usage-mark" aria-label={noProfile ? t("models.noProfile") : undefined} className={cn("mx-auto size-2 rounded-full", noProfile ? "border border-foreground" : "bg-foreground")} /></Hint> : <span className="mx-auto size-2" aria-hidden="true" />}
        <span className={cn("flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1", !enabled.length && "text-ink3")}>
          <span className="wrap-anywhere font-medium">{member.model}</span>
          {showProvider && <span data-slot="model-provider" className="text-xs text-ink3">{member.provider}</span>}
          {data.executionNodes.length > 1 && <span className="text-xs text-ink3">{member.nodeAlias}</span>}
          {!row.available && !harnessState && <Hint text={row.reasons.length ? <ReasonMessages reasons={row.reasons} /> : undefined} description={reasonTexts(row.reasons, t).join(" · ") || undefined}>
            <span className="text-xs text-ink3">{t("models.unavailable")}</span>
          </Hint>}
          {row.pending && <Hint text={pendingHint(row, t)}><span className="text-xs text-ink3">{t("models.pending")}</span></Hint>}
          {row.fresh && <span className="border border-line2 px-1 text-xs text-ink2">{t("models.fresh")}</span>}
          {changed && !expanded && <UnsavedMark label={t("unsaved")} />}
        </span>
        <span className="col-start-2 row-start-2 flex min-h-4 min-w-0 flex-wrap items-center gap-x-6 gap-y-1 text-xs sm:col-start-auto sm:row-start-auto">
          {enabled.map(chip => <span key={chip.buddy.buddyId} data-slot="enabled-effort" className="inline-flex items-center gap-1.5">
            <BuddyName buddy={chip.buddy}><span>{chip.effort}</span></BuddyName>
            {chip.preference && <span className="text-ink2">{t(`preference.${chip.preference}`)}</span>}
          </span>)}
        </span>
        <span className="col-start-3 row-start-1 flex justify-end sm:col-start-auto sm:row-start-auto">
          <ChevronDownIcon data-slot="model-chevron" size={14} aria-hidden="true" className={cn("shrink-0 text-ink3 transition-transform duration-200 motion-reduce:transition-none", expanded && "rotate-180 text-foreground")} />
        </span>
      </button>
    </CollapsibleTrigger>
    {row.quotaGroup && <div className="flex min-w-0 items-center px-3 pb-2 pl-10 sm:border-l sm:p-2 sm:pl-3">
      <ModelQuota group={row.quotaGroup} cooling={cooling} onNavigate={onNavigate} />
    </div>}
  </div>;
}
