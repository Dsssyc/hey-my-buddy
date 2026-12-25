import { cn } from "cn";
import { Layers } from "lucide-react";
import { useTranslation } from "react-i18next";
import { Hint } from "@/components/hint";
import { harnessName } from "../buddy-display";
import { formatNumber } from "../i18n/format";
import type { GroupMember } from "../types";
import { HarnessLogo } from "./HarnessLogo";

const countMark = "shrink-0 rounded-sm border border-line2 bg-selection px-0.5 text-xs leading-none text-foreground tabular-nums";

export function HarnessSlot({ harnesses }: { harnesses: readonly string[] }) {
  const { t } = useTranslation("buddies");
  const [first, second] = harnesses;
  const names = harnesses.map(harnessName).join(" · ");
  const description = second ? t("limits.harnessList", { n: formatNumber(harnesses.length), names }) : undefined;
  return <Hint text={description}>
    <span data-slot="harness-slot" aria-label={names || undefined} className="flex h-5 w-9 shrink-0 items-center justify-center">
      {!first ? <Layers size={15} aria-hidden="true" className="text-ink3" />
        : !second ? <HarnessLogo harness={first} className="size-4" />
        : <>
          <HarnessLogo harness={first} className="size-3.5" />
          {harnesses.length === 2
            ? <HarnessLogo harness={second} className="-ml-0.5 size-3.5 rounded-sm ring-1 ring-card" />
            : <span data-slot="harness-slot-count" className={cn(countMark, "-ml-0.5 ring-1 ring-card")} aria-hidden="true">+{formatNumber(harnesses.length - 1)}</span>}
        </>}
    </span>
  </Hint>;
}

export function GroupHarnessEyebrow({ harnesses, members, provider }: {
  harnesses: readonly string[]; members: readonly GroupMember[]; provider?: string;
}) {
  const { t } = useTranslation("buddies");
  if (!harnesses.length) return null;
  const hidden = harnesses.slice(4);
  const scope = harnesses.length > 1 ? t("limits.memberScope", {
    nodes: formatNumber(new Set(members.map(member => member.nodeId)).size),
    count: formatNumber(members.length),
  }) : null;
  return <div data-slot="group-harness-eyebrow" className="flex flex-wrap items-center gap-2 text-xs text-ink2">
    {harnesses.slice(0, 4).map(harness => <span key={harness} className="inline-flex items-center gap-1.5 font-medium text-foreground">
      <HarnessLogo harness={harness} className="size-4" />{harnessName(harness)}
    </span>)}
    {hidden.length > 0 && <Hint text={hidden.map(harnessName).join(" · ")}>
      <span tabIndex={0} data-slot="harness-overflow" className={countMark}>+{formatNumber(hidden.length)}</span>
    </Hint>}
    {provider && <span className="text-ink3">· {provider}</span>}
    {scope && <span>{scope}</span>}
  </div>;
}
