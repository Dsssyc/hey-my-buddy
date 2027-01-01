import { ArrowUpRight } from "lucide-react";
import { useTranslation } from "react-i18next";
import { Hint } from "../components/hint";
import { Switch } from "../components/ui/switch";
import { Section } from "./Section";

export type MeshSettingsState = {
  enabled: boolean;
  locked: boolean;
  hasNodes: boolean;
  hasBridges: boolean;
  onToggle: (enabled: boolean) => void;
};

export function MeshSection({ mesh }: { mesh: MeshSettingsState }) {
  const { t } = useTranslation("settings");
  const lockReason = !mesh.locked ? undefined
    : mesh.hasNodes && mesh.hasBridges ? t("mesh.lockedBoth")
      : mesh.hasBridges ? t("mesh.lockedBridges")
        : t("mesh.lockedNodes");
  return <Section title={t("mesh.title")}>
    <div className="min-w-0 space-y-2.5">
      <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
        <label className="flex min-h-8 items-center gap-3">
          <Hint text={lockReason}>
            <Switch
              checked={mesh.enabled}
              aria-disabled={mesh.locked || undefined}
              onCheckedChange={checked => { if (!mesh.locked) mesh.onToggle(checked); }}
            />
          </Hint>
          <span>{t("mesh.enable")}</span>
        </label>
        {mesh.enabled && <a href="#mesh"
          className="inline-flex items-center gap-1 text-xs text-ink2 underline decoration-line2 underline-offset-4 transition-colors duration-150 hover:text-ink hover:decoration-ink focus-visible:rounded-sm focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring motion-reduce:transition-none">
          {t("mesh.openMesh")}<ArrowUpRight className="size-3.5" aria-hidden="true" />
        </a>}
      </div>
      <p className="max-w-[560px] text-xs leading-relaxed text-ink2">
        {lockReason ?? t("mesh.description")}
      </p>
    </div>
  </Section>;
}
