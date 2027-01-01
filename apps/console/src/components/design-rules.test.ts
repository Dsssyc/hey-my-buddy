import { describe, expect, it } from "vitest";

const sources = import.meta.glob<string>(["../**/*.{tsx,css}", "!../**/*.test.tsx", "!../**/*.fixtures.tsx", "!../**/*.testing.tsx"], { query: "?raw", import: "default", eager: true });
const paletteClass = /\b(?:bg|text|border|ring|fill|stroke)-(?:black|white|(?:slate|gray|zinc|neutral|stone|red|orange|amber|yellow|lime|green|emerald|teal|cyan|sky|blue|indigo|violet|purple|fuchsia|pink|rose)-\d+)\b/;
const sessionCaptionSizes: Record<string, RegExp> = {
  "../session-view/SessionBlocks.tsx": /text-\[(?:11|11\.5)px\]/g,
  "../task-detail/LiveActivity.tsx": /text-\[11\.5px\]/g,
  "../task-detail/StepStrip.tsx": /text-\[11\.5px\]/g,
};

describe("the console's shared design vocabulary", () => {
  it("uses theme colours, the approved text sizes and component explanations", () => {
    const violations: string[] = [];
    for (const [path, source] of Object.entries(sources)) {
      if (path.endsWith("tokens.css")) continue;
      if (/#[\da-f]{3,8}\b|\brgba?\(|!important/i.test(source) || paletteClass.test(source)) violations.push(`${path}: colour or important`);
      if (/<[a-z][^>]*\stitle\s*=/s.test(source)) violations.push(`${path}: native title`);
      // ADR-024 session prose and ADR-016 macro task rows have approved sizes.
      const captions = sessionCaptionSizes[path] ? source.replace(sessionCaptionSizes[path], "text-xs") : source;
      const typography = path.includes("../session-view/") ? captions.replace(/text-\[(?:13|14\.5)px\]/g, "text-sm")
        : path.endsWith("../MacroTaskList.tsx") ? captions.replace(/text-\[(?:12\.5|13)px\]/g, "text-sm") : captions;
      const size = path.startsWith("../buddies/") ? /\btext-\[\d/ : /\btext-\[(?!12px\]|14px\]|16px\]|18px\])\d/;
      if (size.test(typography) || /\btext-[2-9]?xl\b|fontSize\s*:/.test(typography)) violations.push(`${path}: text size`);
      if (/--(?:canvas|subtle|muted|faint|line-strong|accent(?:-wash|-dark|-soft|-line)?|on-accent|warning(?:-wash|-line)?|danger(?:-wash|-line)?|on-danger|focus|edit-(?:surface|line|wash)|pref-[\w-]+)\b/.test(source)) violations.push(`${path}: retired token`);
    }
    expect(violations).toEqual([]);
  });
});
