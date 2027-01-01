import type { ReactNode } from "react";
import { cn } from "cn";
import { useTranslation } from "react-i18next";
import { ScrollingTitle } from "../components/ScrollingTitle";
import { ScrollArea } from "@/components/ui/scroll-area";
import { StateMark } from "@/components/ui/state-mark";
import { formatNumber } from "../i18n/format";
import type { ExecutionNode, GroupMember } from "../types";
import { HarnessLogo } from "./HarnessLogo";

export const memberRowClass = "grid min-h-(--limit-member-row-height) min-w-0 grid-cols-[16px_18px_minmax(0,1fr)_var(--member-actions)] items-center gap-x-1.5 gap-y-0.5 px-2 py-2.5 text-xs @min-[550px]:py-2 @min-[550px]:grid-cols-[16px_18px_minmax(0,1fr)_10.5rem_6.25rem_var(--member-actions)] @min-[550px]:gap-x-2 @min-[550px]:px-4";

export function LimitMemberList({ className, children }: { className: string; children: ReactNode }) {
  return <ScrollArea data-slot="limit-member-list" type="auto"
    className={cn("border bg-card [--limit-member-row-height:5.75rem] @min-[550px]:[--limit-member-row-height:3.5rem] [&>[data-slot=scroll-area-scrollbar]]:pointer-events-auto [&>[data-slot=scroll-area-scrollbar]]:opacity-100", className)}
    viewportProps={{ className: "max-h-[calc(6*var(--limit-member-row-height))] [&>div]:block!" }}>
    {children}
  </ScrollArea>;
}

export function MemberNode({ member, node, local }: { member: GroupMember; node?: ExecutionNode; local: boolean }) {
  return <span data-slot="limit-node-badge" className={cn("min-w-0 border-l-2 pl-2 text-xs leading-4",
    local ? "border-line2 text-foreground" : "border-live text-live")}>
    <ScrollingTitle text={member.nodeAlias} trigger="cell" compact className="font-medium" />
    {node?.userAlias && node.userAlias !== node.nodeName &&
      <ScrollingTitle text={node.nodeName} trigger="cell" compact className="font-mono text-xs text-ink3" />}
  </span>;
}

export function MemberState({ enabled }: { enabled: number }) {
  const { t } = useTranslation("buddies");
  return <span data-slot="limit-member-state" className="inline-flex min-w-0 items-center gap-1.5 whitespace-nowrap text-xs text-ink2">
    <StateMark kind={enabled ? "live" : "idle"} className="shrink-0" />
    {enabled ? t("limits.enabled", { n: formatNumber(enabled) }) : t("limits.disabledMember")}
  </span>;
}

export function LimitMemberCells({ member, node, local, provider, control, actions }: {
  member: GroupMember; node?: ExecutionNode; local: boolean; provider: boolean; control?: ReactNode; actions?: ReactNode;
}) {
  return <>
    <span className="col-start-1 row-start-1">{control}</span>
    <HarnessLogo harness={member.harness} className="col-start-2 row-start-1 size-4" />
    <span className="col-start-3 row-start-1 min-w-0">
      <ScrollingTitle text={member.model} trigger="cell" compact className="text-sm font-medium text-foreground" />
      {provider && <ScrollingTitle text={member.provider} trigger="cell" compact className="text-xs text-ink3" />}
    </span>
    <div className="col-span-full row-start-2 grid min-w-0 grid-cols-[minmax(0,1fr)_6.25rem] items-center gap-x-2 pl-10
      @min-[550px]:contents">
      <MemberNode member={member} node={node} local={local} />
      <MemberState enabled={member.enabledEffortCount} />
    </div>
    <div className="col-start-4 row-start-1 flex justify-end @min-[550px]:col-start-6">{actions}</div>
  </>;
}
