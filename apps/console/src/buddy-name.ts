import type { Buddy } from "./types";

/**
 * The board's recorded pending fact for one buddy (ADR-027 §6): the model is
 * missing from a confirmed catalog reading and is awaiting confirmation. Only
 * the field itself is read — a board or fixture without it carries no pending
 * fact, and the console never computes the confirmation deadline itself.
 */
export function catalogPending(
  buddy: Pick<Buddy, "catalogStatus">,
): boolean {
  return buddy.catalogStatus === "pending";
}

/**
 * User-facing wording for a thinking effort. Every native value — including
 * `off` — is shown as recorded, exactly like `low`, `high` and `max`; only
 * surrounding whitespace is dropped.
 */
export function effortText(effort: string | null | undefined): string {
  return (effort ?? "").trim();
}

/** The recorded parts of a buddy's identity and its display aliases. */
export type BuddyIdentity = {
  nodeId?: string | null;
  nodeAlias?: string | null;
  harness?: string | null;
  provider?: string | null;
  model?: string | null;
  effort?: string | null;
  alias?: string | null;
};

export function buddyNameParts(buddy: BuddyIdentity | null | undefined): string[] {
  return buddy ? [buddy.nodeAlias, buddy.harness, buddy.provider, buddy.model, buddy.effort]
    .filter((part): part is string => Boolean(part)) : [];
}

export function completeBuddyName(buddy: BuddyIdentity | null | undefined): string | null {
  return buddyNameParts(buddy).join(" / ") || null;
}

export function modelServiceName(service: { nodeAlias?: string; harness: string; provider: string; model: string }): string {
  const { nodeAlias, harness, provider, model } = service;
  return buddyNameParts({ nodeAlias, harness, provider, model }).join(" / ");
}
