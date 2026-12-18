import { cn } from "cn";
import codex from "@lobehub/icons-static-svg/icons/codex-color.svg";
import claude from "@lobehub/icons-static-svg/icons/claudecode-color.svg";
import deepseek from "@lobehub/icons-static-svg/icons/deepseek-color.svg";
import zai from "@lobehub/icons-static-svg/icons/zai.svg";
import antigravity from "@lobehub/icons-static-svg/icons/antigravity-color.svg";

const logos: Record<string, string> = { codex, claude, dsh: deepseek, zcode: zai, antigravity };

/** Native harness marks retain their colours; the monochrome mark follows the text. */
export function HarnessLogo({ harness, className }: { harness: string; className?: string }) {
  const src = logos[harness];
  const slot = cn("block size-6 shrink-0", className);
  if (!src) return <span aria-hidden="true" className={slot} />;
  return harness === "zcode"
    ? <span aria-hidden="true" data-slot="harness-logo" className={`${slot} bg-current`} style={{ maskImage: `url("${src}")`, maskPosition: "center", maskSize: "contain", maskRepeat: "no-repeat" }} />
    : <img alt="" className={`${slot} object-contain`} src={src} />;
}
