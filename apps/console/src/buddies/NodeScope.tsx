import { cn } from "cn";
import { useTranslation } from "react-i18next";
import type { ExecutionNode } from "../types";

export function NodeScope({ nodes, value, includeAll = false, onChange }: {
  nodes: ExecutionNode[]; value: string | undefined; includeAll?: boolean; onChange: (nodeId: string | undefined) => void;
}) {
  const { t } = useTranslation("buddies");
  if (nodes.length < 2) return null;
  const choices = nodes.map(node => ({ id: node.nodeId, label: node.alias }));
  return <div role="group" aria-label={t("nodeScope.label")} data-slot="node-scope"
    className="flex min-w-0 max-w-full flex-wrap items-center gap-x-3 gap-y-1">
    {[...(includeAll ? [{ id: undefined, label: t("nodeScope.all") }] : []), ...choices].map(({ id, label }) =>
      <button key={id ?? "all"} type="button" aria-pressed={id === value} onClick={() => onChange(id)}
        className={cn("min-h-7 min-w-0 cursor-pointer border-b-2 px-1 wrap-anywhere text-xs outline-none focus-visible:ring-2 focus-visible:ring-ring",
          id === value ? "border-foreground font-medium text-foreground" : "border-transparent text-ink2 hover:text-foreground transition-colors duration-150 motion-reduce:transition-none")}>{label}</button>)}
  </div>;
}
