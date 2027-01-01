import { Ban, ChevronsUp, Pin } from "lucide-react";
import { useTranslation } from "react-i18next";
import { Hint } from "@/components/hint";
import type { PreferenceMode } from "../types";

const glyphs = {
  prefer: { Icon: ChevronsUp, tone: "text-live" },
  pin: { Icon: Pin, tone: "text-foreground" },
  exclude: { Icon: Ban, tone: "text-ink3" },
};

export function PreferenceGlyph({ mode, size = 14 }: { mode: PreferenceMode; size?: number }) {
  const { Icon, tone } = glyphs[mode];
  return <Icon aria-hidden="true" size={size} className={tone} />;
}

export function PreferenceIcon({ mode, note }: {
  mode: PreferenceMode | "unset" | null;
  note?: string | null;
}) {
  const { t } = useTranslation("buddies");
  const label = mode && mode !== "unset" ? t(`preference.${mode}`) : undefined;
  return <Hint text={label && note?.trim() ? `${label} · ${note.trim()}` : label}>
    <span data-slot="preference-icon" data-preference={mode ?? "unset"} aria-label={label}
      className="inline-flex size-4 shrink-0 items-center justify-center">
      {mode && mode !== "unset" && <PreferenceGlyph mode={mode} />}
    </span>
  </Hint>;
}
