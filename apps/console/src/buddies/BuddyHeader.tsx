import type { TFunction } from "i18next";
import { useTranslation } from "react-i18next";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { UnderlineNav } from "../components/UnderlineNav";
import type { BuddyAttention } from "./attention";
import { buddyHash } from "./navigation";
import type { BuddyLocation, BuddyView } from "./navigation";

const sectionClass = "relative flex h-full items-center gap-1.5 whitespace-nowrap text-ink2 outline-none transition-colors duration-150 hover:text-foreground motion-reduce:transition-none focus-visible:ring-[3px] focus-visible:ring-ring/50 aria-[current=page]:font-medium aria-[current=page]:text-foreground aria-[current=page]:after:absolute aria-[current=page]:after:inset-x-0 aria-[current=page]:after:bottom-0 aria-[current=page]:after:h-0.5 aria-[current=page]:after:bg-foreground";

/** What each mark on the Buddy page says, in words: on the Router and directory sections. */
export function attentionHints(attention: BuddyAttention, t: TFunction<"buddies">): { roles?: string } {
  return {
    roles: attention.roles ? t(`attention.${attention.roles}`) : undefined,
  };
}

/** A link to one view of the page; a mark on it says where something waits, and what on hover, on focus and to a screen reader. */
function ViewLink({ view, label, current, className, hint, onNavigate }: {
  view: BuddyView; label: string; current: boolean; className: string; hint?: string; onNavigate: (next: BuddyLocation) => void;
}) {
  const anchor = <a href={buddyHash({ view })} aria-current={current ? "page" : undefined} className={className}
    onClick={event => { event.preventDefault(); onNavigate({ view }); }}>
    {label}
    {hint && <span className="size-1.5 rounded-full bg-hand-mark" aria-hidden="true" />}
    {hint && <span className="sr-only">{hint}</span>}
  </a>;
  return hint ? <Tooltip><TooltipTrigger asChild>{anchor}</TooltipTrigger><TooltipContent>{hint}</TooltipContent></Tooltip> : anchor;
}

/** The Buddy page's directory, Router and evaluation sections. */
export function BuddyHeader({ location, attention, onNavigate, harnessCount, enabled, total, coolingCount = 0 }: {
  harnessCount: number; enabled: number; total: number; coolingCount?: number;
  location: BuddyLocation; attention: BuddyAttention; onNavigate: (next: BuddyLocation) => void;
}) {
  const { t } = useTranslation("buddies");
  const hints = attentionHints(attention, t);
  const limitsHint = coolingCount > 0 ? t("limits.headerCoolingHint", { n: coolingCount }) : undefined;
  return <div data-slot="buddy-header" className="relative flex h-9 shrink-0 items-center justify-between gap-3 bg-card px-3 before:pointer-events-none before:absolute before:inset-x-0 before:bottom-0 before:h-px before:bg-border sm:gap-6 sm:px-6"><UnderlineNav aria-label={t("sections.label")} className="relative z-10 flex h-full min-w-0 items-center gap-2.5 overflow-x-auto overflow-y-hidden [scrollbar-width:none] [&::-webkit-scrollbar]:hidden sm:gap-[22px]">
    <ViewLink view="harness" label={t("sections.harness")} current={location.view === "harness"} className={sectionClass} onNavigate={onNavigate} />
    <ViewLink view="models" label={t("sections.models")} current={location.view === "models"} className={sectionClass}
      onNavigate={onNavigate} />
    <ViewLink view="limits" label={t("sections.limits")} current={location.view === "limits"} className={sectionClass} hint={limitsHint} onNavigate={onNavigate} />
    <ViewLink view="router" label={t("sections.router")} current={location.view === "router"} className={sectionClass} hint={hints.roles} onNavigate={onNavigate} />
    <ViewLink view="evaluation" label={t("sections.evaluation")} current={location.view === "evaluation"} className={sectionClass} onNavigate={onNavigate} />
  </UnderlineNav><span className="max-sm:hidden whitespace-nowrap text-xs text-ink2 tabular-nums" role="status">{t("sections.summary", { n: harnessCount, enabled, total })}</span></div>;
}
