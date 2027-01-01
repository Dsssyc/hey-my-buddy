import { useEffect, useId, useState } from "react";
import { useTranslation } from "react-i18next";
import { errorText } from "../api";
import { Button } from "../components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle, DialogTrigger } from "../components/ui/dialog";
import { Input } from "../components/ui/input";
import { formatNumber } from "../i18n/format";
import { workspaceRootSchema, type WorkspaceRoot } from "./types";
import type { NodeActions } from "./use-node-actions";

export function WorkspaceRootDialog({ root, platform, actions, active }: {
  root: WorkspaceRoot; platform: string; actions: NodeActions; active: boolean;
}) {
  const { t } = useTranslation("nodes");
  const id = useId();
  const [open, setOpen] = useState(false);
  const [value, setValue] = useState("");
  const [invalid, setInvalid] = useState(false);
  const [submitted, setSubmitted] = useState(false);
  const trimmed = value.trim();
  const windowsUnits = trimmed
    ? (trimmed.replace(/[\\/]+$/, "") + "/hmb/w-aaaaaaaaaaaaaa-ffffff/work.removing").length
    : root.windowsUtf16Units;
  const windows = platform === "win32" || platform === "windows";
  useEffect(() => { if (!active) setOpen(false); }, [active]);

  async function save(next: string | null) {
    if (!actions.canWrite) return;
    if (next !== null && !(windows ? /^(?:[A-Za-z]:[\\/]|[\\/]{2}[^\\/]+[\\/][^\\/]+)/.test(next) : next.startsWith("/"))) {
      setInvalid(true);
      return;
    }
    setInvalid(false);
    setSubmitted(true);
    if (await actions.run("node_workspace_root", { path: next }, { schema: workspaceRootSchema })) setOpen(false);
  }

  return <Dialog open={open} onOpenChange={next => {
    if (actions.busy) return;
    if (next) {
      setValue(root.workspaceRoot ?? "");
      setInvalid(false);
      setSubmitted(false);
    }
    setOpen(next);
  }}>
    <div className="flex min-w-0 flex-wrap items-center gap-x-2 gap-y-1">
      {root.workspaceRoot === null && <span>{t("workspaceRoot.default")}</span>}
      <code className={`min-w-0 wrap-anywhere ${root.workspaceRoot === null ? "text-ink3" : ""}`}>{root.workspaceRoot ?? root.defaultRoot}</code>
      <DialogTrigger asChild><Button type="button" variant="outline" size="sm" disabled={!actions.canWrite}>{t("workspaceRoot.change")}</Button></DialogTrigger>
    </div>
    <DialogContent className="sm:max-w-md">
      <DialogHeader>
        <DialogTitle>{t("workspaceRoot.label")}</DialogTitle>
        <DialogDescription>{t("workspaceRoot.newAllocations")}</DialogDescription>
      </DialogHeader>
      <form className="space-y-4" onSubmit={event => { event.preventDefault(); void save(trimmed); }}>
        <div className="space-y-2 text-xs">
          <label htmlFor={id}>{t("workspaceRoot.path")}</label>
          <Input id={id} className="font-mono" value={value} placeholder={root.defaultRoot} autoComplete="off" spellCheck={false}
            disabled={actions.busy} aria-invalid={invalid || undefined}
            onChange={event => { setValue(event.target.value); setInvalid(false); setSubmitted(false); }} />
          {windowsUnits > 120 && <p className="text-ink2">{t("workspaceRoot.windowsBudget", { units: formatNumber(windowsUnits) })}</p>}
          {/\s|[^\x00-\x7f]/.test(value) && <p className="text-ink2">{t("workspaceRoot.toolchainRisk")}</p>}
          {invalid && <p role="alert" className="text-fail">{t("workspaceRoot.invalid")}</p>}
          {submitted && actions.error != null && <p role="alert" className="text-fail">{errorText(actions.error)}</p>}
        </div>
        <DialogFooter className="sm:justify-between">
          <Button type="button" variant="outline" disabled={!actions.canWrite || root.workspaceRoot === null}
            onClick={() => void save(null)}>{t("workspaceRoot.restore")}</Button>
          <div className="flex gap-2">
            <Button type="button" variant="outline" disabled={actions.busy} onClick={() => setOpen(false)}>{t("workspaceRoot.cancel")}</Button>
            <Button type="submit" disabled={!actions.canWrite}>{t("workspaceRoot.save")}</Button>
          </div>
        </DialogFooter>
      </form>
    </DialogContent>
  </Dialog>;
}
