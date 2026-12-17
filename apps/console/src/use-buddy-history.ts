import { useCopyState } from "./i18n/use-copy-state";
import i18n from "i18next";
import { useCallback, useEffect, useRef, useState } from "react";
import type { ConsoleApi } from "./api";
import { ApiError, errorText, validPreferences } from "./api";
import { modelServiceKey } from "./console-data";
import { buddyReadSchema, modelSchema, modelCorrespondenceSchema } from "./types";
import type { ModelService, BuddyPage, Snapshot } from "./types";

/** One bounded page of retained identities, including unavailable history. */
export const BUDDY_PAGE_SIZE = 100;
/**
 * Display budget for the paged view. Entries beyond it stay reachable through a
 * targeted server search, which filters before pagination.
 */
export const MAX_HISTORY_BUDDIES = 600;
/** `buddy_list` accepts at most 200 characters and 8 terms; bound first. */
export const MAX_QUERY_CHARS = 200;
export const MAX_QUERY_TERMS = 8;
/** Typing settles before a server search runs; the view never polls. */
export const FILTER_DEBOUNCE_MS = 300;

/** Rejects an incomplete envelope instead of rendering invented buddy facts. */
function parseBuddyPage(value: unknown): BuddyPage {
  const page = value as BuddyPage | null;
  const valid = !!page
    && Array.isArray(page.buddies)
    && page.buddies.every(row => buddyReadSchema.safeParse(row).success)
    && validPreferences(page.preferences)
    && Array.isArray(page.models)
    && page.models.every(row => modelSchema.safeParse(row).success)
    && Array.isArray(page.modelCorrespondences)
    && page.modelCorrespondences.every(row => modelCorrespondenceSchema.safeParse(row).success)
    && (page.nextCursor === null || typeof page.nextCursor === "string");
  if (!valid) throw new ApiError("INVALID_RESPONSE", () => i18n.t("console:theBuddyHistoryReplyIsIncompleteCheck"));
  return page;
}

/**
 * Bounded server-side search text: whitespace-separated terms, at most 8 of
 * them and at most 200 characters in total. An oversized term is truncated to
 * the remaining budget instead of silently dropping the whole query. The board
 * filters before paging, so a matching retained row is found without loading
 * the whole archive.
 */
export function boundBuddyQuery(raw: string): string {
  const terms = raw.trim().split(/\s+/).filter(Boolean).slice(0, MAX_QUERY_TERMS);
  const kept: string[] = [];
  let length = 0;
  for (const term of terms) {
    const room = MAX_QUERY_CHARS - length - (kept.length ? 1 : 0);
    if (room <= 0) break;
    const bounded = term.slice(0, room);
    if (!bounded) break;
    kept.push(bounded);
    length += bounded.length + (kept.length > 1 ? 1 : 0);
  }
  return kept.join(" ");
}

function addMissing<T extends { buddyId: string }>(current: T[], extra: T[]): T[] {
  const known = new Set(current.map((entry) => entry.buddyId));
  const added = extra.filter((entry) => !known.has(entry.buddyId) && (known.add(entry.buddyId), true));
  return added.length ? [...current, ...added] : current;
}

function addMissingModelServices<T extends ModelService>(current: T[], extra: T[]): T[] {
  const known = new Set(current.map(modelServiceKey));
  const added = extra.filter((entry) => !known.has(modelServiceKey(entry)) && (known.add(modelServiceKey(entry)), true));
  return added.length ? [...current, ...added] : current;
}

function addMissingModels<T extends { modelId: string }>(current: T[], extra: T[]): T[] {
  const known = new Set(current.map(row => row.modelId));
  const added = extra.filter(row => !known.has(row.modelId) && (known.add(row.modelId), true));
  return added.length ? [...current, ...added] : current;
}

/**
 * Appends one page within the current source content generation.
 */
export function mergePage(previous: BuddyPage | null, next: BuddyPage): BuddyPage {
  if (!previous) return next;
  return {
    buddies: addMissing(previous.buddies, next.buddies),
    preferences: addMissing(previous.preferences, next.preferences),
    models: addMissingModels(previous.models, next.models),
    modelCorrespondences: addMissingModelServices(previous.modelCorrespondences, next.modelCorrespondences),
    nextCursor: next.nextCursor,
  };
}

type BuddyHistoryFilters = {
  /** Local search text; it is bounded before it becomes a server query. */
  query: string;
  /** Harness (harness) filter, applied by the server before pagination. */
  harness: string;
  /** Execution node scope, when the catalog is narrowed to one machine. */
  nodeId?: string;
  /** False keeps a hidden view from fetching in the background. */
  enabled: boolean;
  /** A restored browser preference requests the same bounded history. */
  autoOpen?: boolean;
};

/** Snapshot content that can change the retained model history. */
export function historySourceKey(snapshot: Snapshot): string {
  return JSON.stringify({
    eventCursor: snapshot.eventCursor,
    buddies: snapshot.buddies.map(({ buddyId, available, enabled, removal }) => [buddyId, available, enabled, removal]),
    preferences: snapshot.preferences,
    models: snapshot.models,
    modelCorrespondences: snapshot.modelCorrespondences,
    configuration: snapshot.configuration,
    unavailableBuddyCount: snapshot.unavailableBuddyCount,
  });
}

type StoredGeneration = { sourceKey: string; pages: Map<string, BuddyPage> };

/**
 * Pages the retained buddy history through `buddy_list` with
 * `includeUnavailable: true`. Reading it never writes and never calls a model.
 *
 * Pages are cached per filter within the current source content generation so
 * switching back to a previously read node does not re-fetch or flicker, while
 * any snapshot content change invalidates the whole cache so an older generation
 * can never seed a new editor baseline.
 */
export function useBuddyHistory(
  api: ConsoleApi,
  csrfToken: string,
  sourceKey: string,
  filters: BuddyHistoryFilters,
) {
  const query = boundBuddyQuery(filters.query);
  const harness = filters.harness.trim();
  const { nodeId } = filters;
  const filterKey = `${query}\u0000${harness}\u0000${nodeId ?? ""}`;
  const [stored, setStored] = useState<StoredGeneration>(() => ({
    sourceKey,
    pages: new Map(),
  }));
  const [wanted, setWanted] = useState(false);
  const [loadingKey, setLoadingKey] = useState<string | null>(null);
  const [error, setError] = useCopyState();
  const [errorKey, setErrorKey] = useState<string | null>(null);
  const csrf = useRef(csrfToken);
  csrf.current = csrfToken;
  const alive = useRef(true);
  const sequence = useRef(0);
  /** Filter keys whose first page was already requested in this source generation; no retry loop. */
  const requested = useRef<{ sourceKey: string; keys: Set<string> }>({ sourceKey, keys: new Set() });
  if (requested.current.sourceKey !== sourceKey) {
    requested.current = { sourceKey, keys: new Set() };
  }
  const params = useRef({ query, harness, nodeId, sourceKey, key: filterKey });
  params.current = { query, harness, nodeId, sourceKey, key: filterKey };
  useEffect(() => {
    alive.current = true;
    return () => { alive.current = false; };
  }, []);

  const fetchPage = useCallback(async (after: string | undefined, replace: boolean) => {
    const request = ++sequence.current;
    const { query: search, harness, nodeId, sourceKey: source, key } = params.current;
    setLoadingKey(key);
    setError("");
    setErrorKey(null);
    try {
      const value = await api.command<BuddyPage>("buddy_list", {
        includeUnavailable: true,
        limit: BUDDY_PAGE_SIZE,
        ...(search ? { query: search } : {}),
        ...(harness ? { harness: harness } : {}),
        ...(nodeId ? { nodeId } : {}),
        ...(after ? { after } : {}),
      }, csrf.current);
      const next = parseBuddyPage(value);
      if (!alive.current || request !== sequence.current) return;
      // A reply from an older snapshot or filter cannot seed the current view.
      if (key !== params.current.key || source !== params.current.sourceKey) return;
      setStored((previous) => {
        const sameGeneration = previous.sourceKey === source;
        const pages = sameGeneration ? new Map(previous.pages) : new Map<string, BuddyPage>();
        const existing = sameGeneration && !replace ? pages.get(key) ?? null : null;
        pages.set(key, existing ? mergePage(existing, next) : next);
        return { sourceKey: source, pages };
      });
    } catch (failure) {
      if (alive.current && request === sequence.current) {
        setError(() => errorText(failure));
        setErrorKey(key);
      }
    } finally {
      if (alive.current && request === sequence.current) setLoadingKey(null);
    }
  }, [api]);

  // One bounded first-page request per content/filter generation while the
  // retained view is wanted (and visible). A settled generation is not retried.
  useEffect(() => {
    if (!(wanted || filters.autoOpen) || !filters.enabled) return;
    if (requested.current.keys.has(filterKey)) return;
    const timer = setTimeout(() => {
      requested.current.keys.add(filterKey);
      void fetchPage(undefined, true);
    }, FILTER_DEBOUNCE_MS);
    return () => clearTimeout(timer);
  }, [wanted, filters.autoOpen, filters.enabled, sourceKey, filterKey, fetchPage]);

  const page = stored.sourceKey === sourceKey ? stored.pages.get(filterKey) ?? null : null;
  const loaded = page?.buddies.length ?? 0;
  const loading = loadingKey === filterKey;
  const currentError = errorKey === filterKey ? error : "";
  const open = useCallback(() => {
    if (stored.sourceKey !== sourceKey || !stored.pages.has(filterKey)) {
      requested.current.keys.delete(filterKey);
    } else {
      requested.current.keys.add(filterKey);
    }
    setWanted(true);
  }, [sourceKey, filterKey, stored]);
  const reload = useCallback(() => {
    requested.current.keys.delete(filterKey);
    setStored(previous => {
      if (previous.sourceKey !== sourceKey || !previous.pages.has(filterKey)) return previous;
      const pages = new Map(previous.pages);
      pages.delete(filterKey);
      return { sourceKey, pages };
    });
    void fetchPage(undefined, true);
  }, [fetchPage, filterKey, sourceKey]);
  const loadMore = useCallback(() => {
    const cursor = page?.nextCursor;
    if (!cursor || loading || loaded >= MAX_HISTORY_BUDDIES) return;
    void fetchPage(cursor, false);
  }, [page?.nextCursor, loading, loaded, fetchPage]);
  return {
    page,
    loading,
    error: currentError,
    /** True while the current filter still has retained identities to page. */
    hasMore: !!page?.nextCursor && loaded < MAX_HISTORY_BUDDIES,
    limitReached: loaded >= MAX_HISTORY_BUDDIES,
    open,
    reload,
    loadMore,
  };
}
