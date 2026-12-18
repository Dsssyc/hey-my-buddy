import type { ModelServiceGroup } from "./console-data";
import { completeBuddyName, effortText } from "./buddy-name";
import type { Reason } from "./reason";
import type { Buddy } from "./types";

/** Product names for the known harness ids; an unknown id is shown as recorded. */
const HARNESS_NAMES: Record<string, string> = {
  antigravity: "Antigravity",
  claude: "Claude Code",
  codex: "Codex",
  dsh: "DSH",
  zcode: "ZCode",
};

export function harnessName(harness: string): string {
  return HARNESS_NAMES[harness.trim().toLowerCase()] ?? harness;
}

/**
 * Case-insensitive search text for one model service entry (docs/design/buddy-settings.md):
 * the alias, model id and complete identity, the provider,
 * and both the harness id and its harness display name, so "claude code" finds
 * the `claude` harness exactly like "claude" does.
 */
export function modelServiceSearchText(buddy: Buddy): string {
  return [
    buddy.alias, buddy.nodeAlias, buddy.model, buddy.effort, completeBuddyName(buddy),
    buddy.provider, buddy.harness, harnessName(buddy.harness), effortText(buddy.effort),
  ].join(" ").toLowerCase();
}

export function matchesModelService(buddy: Buddy, query: string): boolean {
  const normalize = (value: string) => value.trim().toLowerCase().replace(/\s*\/\s*/g, "/");
  return normalize(modelServiceSearchText(buddy)).includes(normalize(query));
}

type HarnessGroup = {
  harness: string;
  name: string;
  modelServices: ModelServiceGroup[];
  /** No buddy of this harness is available in the directory right now. */
  unavailable: boolean;
  /** Recorded reasons, deduplicated; empty when none were recorded. */
  reasons: Reason[];
};

/** Groups model services by harness, keeping the model service order of `modelServices`. */
export function harnessGroups(modelServices: ModelServiceGroup[], all: Buddy[]): HarnessGroup[] {
  const groups = new Map<string, HarnessGroup>();
  for (const modelService of modelServices) {
    let group = groups.get(modelService.harness);
    if (!group) {
      const members = all.filter((buddy) => buddy.harness === modelService.harness);
      const unavailable = !members.some((buddy) => buddy.available);
      const reasons = unavailable
        ? [...new Map(members.filter(buddy => buddy.unavailableReason).map(buddy => [JSON.stringify(buddy.unavailableReason), buddy.unavailableReason!])).values()]
        : [];
      group = { harness: modelService.harness, name: harnessName(modelService.harness), modelServices: [], unavailable, reasons };
      groups.set(modelService.harness, group);
    }
    group.modelServices.push(modelService);
  }
  return [...groups.values()];
}
