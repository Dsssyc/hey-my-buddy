import { useEffect, useRef, useState } from "react";
import { cn } from "cn";
import { useTranslation } from "react-i18next";
import { Hint } from "@/components/hint";
import { Button } from "@/components/ui/button";
import { ScrollArea } from "@/components/ui/scroll-area";
import { StateMark } from "@/components/ui/state-mark";
import { harnessName } from "../buddy-display";
import { NOTICE_FADE_MS } from "../use-timed-notice";
import { harnessTime } from "./harness";
import type { BuddyLocation } from "./navigation";
import { HarnessDetails } from "./HarnessDetails";
import type { useHarnessActions } from "./use-harness-actions";
import type { ExecutionNode } from "../types";
import { NodeScope } from "./NodeScope";

/** A dedicated, persistent view for checking and configuring harnesses. */
export function HarnessView({ actions, active, hidden, location, nodes, nodeId, onNodeChange, enabledCountByNode }: {
  actions: ReturnType<typeof useHarnessActions>; active: boolean; hidden: boolean; location: BuddyLocation;
  nodes: ExecutionNode[]; nodeId: string | undefined; onNodeChange: (nodeId: string) => void;
  enabledCountByNode?: ReadonlyMap<string, number>;
}) {
  const { t } = useTranslation("buddies");
  const handledTarget = useRef<string | null>(null);
  const rows = actions.rowsFor(nodeId).sort((a, b) => Number(b.status === "ready") - Number(a.status === "ready"));
  const checkedAt = rows.map(row => row.checkedAt).filter((value): value is string => !!value).sort().at(-1);
  const checkedTime = harnessTime(checkedAt);
  useEffect(() => {
    if (!active || location.view !== "harness" || !location.target) {
      handledTarget.current = null;
      return;
    }
    const address = `${nodeId ?? ""}/${location.target}`;
    if (handledTarget.current === address) return;
    const target = document.getElementById(`harness-title-${location.target}`);
    if (!target) return;
    target.focus({ preventScroll: true });
    target.scrollIntoView?.({ block: "nearest" });
    handledTarget.current = address;
  }, [active, location, nodeId, rows]);
  const selectedNode = nodes.find(node => node.nodeId === nodeId);
  const isLocal = selectedNode ? selectedNode.isLocal : true;
  const revoked = selectedNode?.trustState === "revoked";
  const refusal = actions.refusal || (revoked ? t("nodeScope.revoked") : actions.busy ? t("harness.checkAllBusy") : undefined);
  const scopeKey = nodeId ?? "__single__";
  const visible = useRef(!hidden);
  useEffect(() => { visible.current = !hidden; }, [hidden]);
  const [panel, setPanel] = useState({ scopeKey, animated: false });
  if (panel.scopeKey !== scopeKey) setPanel({ scopeKey, animated: visible.current && !hidden });
  return <section hidden={hidden} aria-label={t("sections.harness")} className="view-presence flex min-h-0 flex-1 flex-col bg-background">
    <div data-slot="harness-toolbar" className="min-h-12 shrink-0 border-b bg-card px-3 py-2 text-ink2 sm:px-6">
      <div data-slot="harness-controls" className="mx-auto flex max-w-[1040px] min-w-0 flex-wrap items-center justify-between gap-x-4 gap-y-2 sm:gap-x-6">
        <NodeScope nodes={nodes} value={nodeId} onChange={onNodeChange} enabledCountByNode={enabledCountByNode} active={active} />
        {rows.length > 0 ? <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-sm">
          <span className="inline-flex items-center gap-2"><StateMark kind={rows.filter(row => row.status === "ready").length === rows.length ? "live" : "idle"} />{t("harness.found", { found: rows.filter(row => row.status === "ready").length, total: rows.length })}</span>
          {checkedTime && <span className="text-xs text-ink3 tabular-nums">{t("harness.checkedAt", { time: checkedTime })}</span>}
        </div> : <p className="text-sm text-ink3">{t(revoked ? "nodeScope.revoked" : "harness.empty")}</p>}
        <div className="ml-auto flex items-center gap-2">
          <Hint text={refusal}><Button variant="outline" className="h-7 px-2 text-xs sm:h-8 sm:px-3 sm:text-sm" aria-disabled={!!refusal || undefined}
            onClick={() => { if (!revoked) void actions.run({ kind: "check", nodeId }); }}>{t("harness.checkAll")}</Button></Hint>
        </div>
      </div>
    </div>
    {active && actions.scope === "harness" && actions.actionNodeId === nodeId && (actions.guard || actions.error || actions.note) && <div data-slot="harness-feedback"
      className="notice-collapse shrink-0" data-fading={(!actions.guard && !actions.error && actions.noteFading) || undefined}
      style={!actions.guard && !actions.error && actions.noteFading ? { transitionDuration: `${NOTICE_FADE_MS}ms` } : undefined}>
      <div><div className="border-b bg-card px-3 py-2 text-xs sm:px-6">
        <div className="mx-auto flex max-w-[1040px] flex-wrap items-center gap-x-5 gap-y-1">
          {actions.guard && <p role="status">{actions.guard}</p>}
          {actions.error && <p className="flex flex-wrap items-center gap-2 text-fail" role="alert">{actions.error}{actions.retry && !revoked && <Button variant="outline" size="sm" onClick={() => void actions.run(actions.retry!)}>{t("harness.retry")}</Button>}</p>}
          {actions.note && <p role="status">{actions.note}</p>}
        </div>
      </div></div>
    </div>}
    <ScrollArea key={scopeKey} data-slot="harness-list" className="min-h-0 flex-1" viewportProps={{ className: "[&>div]:block!" }}>
      <div data-slot="harness-stage" className={cn("mx-auto max-w-[1040px] space-y-3 p-3 sm:p-6", panel.animated && "panel-enter")}>
        {(() => {
          const firstUnready = rows.findIndex(row => row.status !== "ready");
          const showDivider = firstUnready > 0;
          return rows.flatMap((row, index) => {
            const muted = row.status !== "ready";
            const card = <div key={`${nodeId ?? ""}/${row.harness}`} data-slot="harness-card" data-muted={muted || undefined}
              className={cn("rounded-(--radius-card) border transition-colors duration-150 motion-reduce:transition-none",
                muted ? "border-line bg-sunk" : "bg-card")}>
              <HarnessDetails row={row} name={harnessName(row.harness)} isLocal={isLocal} muted={muted} canWrite={!actions.refusal && !revoked} refusal={revoked ? t("nodeScope.revoked") : actions.refusal}
                busy={actions.busy} onCheck={() => { if (!revoked) void actions.run({ kind: "check", harness: row.harness, nodeId }); }}
                onSavePath={path => void actions.run({ kind: "set", harness: row.harness, path, nodeId })} />
            </div>;
            return showDivider && index === firstUnready
              ? [<div key="__harness-divider__" role="separator" data-slot="harness-divider" className="my-4 border-t border-line2" />, card]
              : [card];
          });
        })()}
      </div>
    </ScrollArea>
  </section>;
}
