import type { BuddyIdentity } from "../buddy-name";

/** Model and effort: the part of a buddy's name that a line can hold. */
export function modelEffort(buddy: BuddyIdentity | null | undefined): string | null {
  if (!buddy || (!buddy.model && !buddy.effort)) return null;
  return [buddy.model, buddy.effort].filter(Boolean).join(" / ");
}
