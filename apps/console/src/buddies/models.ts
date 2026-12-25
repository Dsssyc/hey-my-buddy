import { formatDateTime } from "../i18n/format";
import type { Reason } from "../reason";
import { reasonText } from "../i18n/reason";
import { modelServiceName } from "../buddy-name";
import type { TFunction } from "i18next";
import { matchesModelService, harnessGroups } from "../buddy-display";
import { modelServiceKey, modelServicePending, modelServices } from "../console-data";
import type { ModelServiceGroup } from "../console-data";
import { effortText } from "../buddy-name";
import type { ConsoleView, HarnessHealth, PreferenceMode, Buddy, ConcurrencyGroup, CoolingGroup, Snapshot } from "../types";

/** One buddy on the reasoning-effort scale of one model. */
export type BuddyChip = {
  buddy: Buddy;
  effort: string;
  /** This buddy's preference. */
  preference: PreferenceMode | null;
  preferenceNote: string | null;
  /** The draft differs from what is published: the switch or the buddy's own preference. */
  unsaved: boolean;
};

/** One model row within a harness section. */
export type ModelRow = {
  key: string;
  modelService: ModelServiceGroup;
  chips: BuddyChip[];
  available: boolean;
  /** Why its buddies are unavailable, as recorded; empty when nothing was recorded. */
  reasons: Reason[];
  pending: boolean;
  pendingSince: string | null;
  fresh: boolean;
  concurrencyGroup: ConcurrencyGroup | undefined;
  coolingGroup: CoolingGroup | undefined;
};

/** The rows of one harness, which fold into a single row. */
export type HarnessBlock = {
  harness: string;
  name: string;
  /** Set only when the harness makes its buddies unavailable: its recorded state, or `unavailable`. */
  state: string | null;
  reasons: Reason[];
  folded: boolean;
  models: ModelRow[];
  providers: string[];
  enabled: number;
  total: number;
};

type ModelFilters = { query: string; enabledOnly: boolean; showUnavailable: boolean };

/**
 * The models the two filters and the search leave. A model is listed when at
 * least one of its buddies passes: 只看已启用 keeps models with an enabled buddy,
 * and 显示不可用 adds the models that have no available buddy at all.
 */
export function listedModels(buddies: Buddy[], { query, enabledOnly, showUnavailable }: ModelFilters): ModelServiceGroup[] {
  return modelServices(buddies).filter(modelService => {
    const shown = showUnavailable ? modelService.buddies : modelService.buddies.filter(buddy => buddy.available);
    return shown.length > 0
      && (!enabledOnly || shown.some(buddy => buddy.enabled))
      && modelService.buddies.some(buddy => matchesModelService(buddy, query));
  });
}

function reasonsOf(buddies: Buddy[]): Reason[] {
  return [...new Map(buddies.filter(buddy => !buddy.available && buddy.unavailableReason)
    .map(buddy => [JSON.stringify(buddy.unavailableReason), buddy.unavailableReason!])).values()];
}

/**
 * The table's content. `data` is the view being edited and `recorded` what is
 * published, so that a difference between them is what is not saved yet. A
 * harness with no enabled buddy, or one that cannot work, starts folded until
 * the user says otherwise.
 */
export function harnessBlocks({ listed, data, recorded, harnesses, folded, fresh, unfoldReady = false }: {
  listed: ModelServiceGroup[]; data: ConsoleView; recorded: Snapshot; harnesses: HarnessHealth[];
  folded: Record<string, boolean>; fresh: ReadonlySet<string>; unfoldReady?: boolean;
}): HarnessBlock[] {
  const concurrencyByKey = new Map(recorded.concurrencyGroups.flatMap(group => group.members.map(member => [modelServiceKey(member), group] as const)));
  const coolingByKey = new Map(recorded.coolingGroups.flatMap(group => group.members.map(member => [modelServiceKey(member), group] as const)));
  const blocks = harnessGroups(listed, data.buddies).map((group): HarnessBlock => {
    const health = harnesses.find(row => row.harness === group.harness);
    const models = group.modelServices.map((modelService): ModelRow => {
      const pending = modelServicePending(modelService.buddies);
      return {
        key: modelService.key,
        modelService,
        chips: modelService.buddies.map(buddy => {
          const published = recorded.buddies.find(entry => entry.buddyId === buddy.buddyId);
          const own = (source: { preferences: ConsoleView["preferences"] }) =>
            source.preferences.find(entry => entry.buddyId === buddy.buddyId);
          const preference = own(data);
          const publishedPreference = own(recorded);
          return {
            buddy,
            effort: effortText(buddy.effort),
            preference: preference?.mode ?? null,
            preferenceNote: preference?.note ?? null,
            unsaved: (!!published && (published.enabled !== buddy.enabled || published.alias !== buddy.alias))
              || preference?.mode !== publishedPreference?.mode || (preference?.note ?? "") !== (publishedPreference?.note ?? ""),
          };
        }),
        available: modelService.buddies.some(buddy => buddy.available),
        reasons: reasonsOf(modelService.buddies),
        pending: pending.pending,
        pendingSince: pending.since,
        fresh: fresh.has(modelService.key),
        concurrencyGroup: concurrencyByKey.get(modelService.key),
        coolingGroup: coolingByKey.get(modelService.key),
      };
    });
    const buddies = models.flatMap(model => model.chips);
    const enabled = buddies.filter(chip => chip.buddy.enabled).length;
    const state = !group.unavailable ? null : health && health.status !== "ready" ? health.status : "unavailable";
    return {
      harness: group.harness,
      name: group.name,
      state,
      reasons: group.reasons,
      folded: folded[group.harness] ?? (state !== null || (!unfoldReady && enabled === 0)),
      models,
      providers: [...new Set(models.map(model => model.modelService.provider))],
      enabled,
      total: buddies.length,
    };
  });
  // The harnesses that can work come first.
  return [...blocks.filter(block => !block.state), ...blocks.filter(block => block.state)];
}

/** The state a harness is in when it keeps its buddies from working, in words. */
export function harnessStateText(state: string, t: TFunction<"buddies">): string {
  const known = ["missing", "login-required", "unhealthy", "unknown", "unavailable"] as const;
  const key = known.find(name => name === state);
  // A state this console does not know yet stays visible as the board recorded it.
  return key ? t(`models.harnessState.${key}`) : state;
}

/** Each program reason is read in the current language; a stated harness cause is not repeated. */
export function reasonTexts(reasons: Reason[], _t: TFunction<"buddies">, harnessSaid = false): string[] {
  return [...new Set(reasons.filter(reason => !harnessSaid || !reason.code.startsWith("harness.")).map(reason => reasonText(reason)))];
}

/** The catalog title of a model service. */
export function modelIdentity(modelService: { harness: string; provider: string; buddies: Buddy[] }): string {
  const { nodeAlias, harness, provider, model } = modelService.buddies[0];
  return modelServiceName({ nodeAlias, harness, provider, model });
}

/** Missing from the latest read remains usable until the one-hour recheck. */
export function pendingHint(row: ModelRow, t: TFunction<"buddies">): string {
  return row.pendingSince ? t("models.pendingHint", { time: formatDateTime(Date.parse(row.pendingSince)) }) : t("models.pendingHintNoTime");
}
