import { HARNESS_ORDER } from "../api";
import { harnessName } from "../buddy-display";
import type { ExecutionNode, QuotaGroup, QuotaMember } from "../types";

export type QuotaBadge =
  | { kind: "crossHarness"; count: number }
  | { kind: "multiNode"; count: number }
  | { kind: "shared"; count: number }
  | { kind: "empty" };

export type QuotaGroupSummary = {
  group: QuotaGroup;
  title: string;
  eyebrow: { harness: string; provider: string } | null;
  harnesses: string[];
  isDefaultAutoName: boolean;
  isCrossHarness: boolean;
  isMultiNode: boolean;
  isShared: boolean;
  isActive: boolean;
  isCooling: boolean;
  isEmpty: boolean;
  hasEnabled: boolean;
  enabledMemberCount: number;
  disabledMemberCount: number;
  isVisibleWhenEnabledOnly: boolean;
  isFeatured: boolean;
  badge: QuotaBadge | null;
};

export function quotaGroupElementId(groupId: string) {
  return `quota-group-${groupId}`;
}

function harnessModelKey({ harness, model }: Pick<QuotaMember, "harness" | "model">) {
  return JSON.stringify([harness, model]);
}

export function defaultGroupName(member: Pick<QuotaMember, "harness" | "provider" | "model">) {
  return `${member.harness} / ${member.provider} / ${member.model}`;
}

export function providersByHarnessModel(groups: QuotaGroup[]): Map<string, Set<string>> {
  const map = new Map<string, Set<string>>();
  for (const group of groups) {
    for (const member of group.members) {
      const key = harnessModelKey(member);
      const set = map.get(key) ?? new Set<string>();
      set.add(member.provider);
      map.set(key, set);
    }
  }
  return map;
}

const harnessRank = new Map<string, number>(HARNESS_ORDER.map((name, index) => [name, index]));

function uniqueHarnesses(members: QuotaMember[]): string[] {
  return [...new Set(members.map(member => member.harness))].sort((a, b) => {
    const ra = harnessRank.get(a) ?? Number.MAX_SAFE_INTEGER;
    const rb = harnessRank.get(b) ?? Number.MAX_SAFE_INTEGER;
    return ra !== rb ? ra - rb : a.localeCompare(b);
  });
}

export function visibleDefaultProviders(summaries: QuotaGroupSummary[]): Map<string, Set<string>> {
  const map = new Map<string, Set<string>>();
  for (const summary of summaries) {
    if (!summary.eyebrow) continue;
    const key = harnessModelKey({ harness: summary.eyebrow.harness, model: summary.title });
    const set = map.get(key) ?? new Set<string>();
    set.add(summary.eyebrow.provider);
    map.set(key, set);
  }
  return map;
}

export function visibleSubtitle(summary: QuotaGroupSummary, visibleProviders: Map<string, Set<string>>): string | null {
  if (!summary.eyebrow) return null;
  const key = harnessModelKey({ harness: summary.eyebrow.harness, model: summary.title });
  return (visibleProviders.get(key)?.size ?? 0) > 1 ? summary.eyebrow.provider : null;
}

export function describeGroup(
  group: QuotaGroup,
  cooling: Set<string>,
): QuotaGroupSummary {
  const { members } = group;
  const first = members[0];
  const sameModelService = first !== undefined && members.every(member =>
    member.harness === first.harness && member.provider === first.provider && member.model === first.model);
  const isDefaultAutoName = sameModelService && group.name === defaultGroupName(first);
  const harnesses = uniqueHarnesses(members);
  const distinctNodes = new Set(members.map(member => member.nodeId)).size;
  const distinctModels = new Set(members.map(member => JSON.stringify([member.harness, member.provider, member.model]))).size;
  const enabledMemberCount = members.filter(member => member.enabledEffortCount > 0).length;
  const disabledMemberCount = members.length - enabledMemberCount;
  const hasEnabled = enabledMemberCount > 0;
  const isActive = group.active > 0;
  const isCooling = cooling.has(group.groupId);
  const isEmpty = members.length === 0;
  const isShared = members.length > 1;
  const isCrossHarness = harnesses.length > 1;
  const isMultiNode = distinctNodes > 1;

  const title = isDefaultAutoName ? first.model : group.name;
  const eyebrow = isDefaultAutoName ? { harness: first.harness, provider: first.provider } : null;

  let badge: QuotaBadge | null = null;
  if (isEmpty) badge = { kind: "empty" };
  else if (isCrossHarness) badge = { kind: "crossHarness", count: members.length };
  else if (isMultiNode && distinctModels === 1) badge = { kind: "multiNode", count: distinctNodes };
  else if (isShared) badge = { kind: "shared", count: members.length };

  const isVisibleWhenEnabledOnly = hasEnabled || isActive || isCooling || isEmpty;
  const isFeatured = isShared || !isDefaultAutoName || isActive || isCooling || isEmpty;

  return {
    group,
    title,
    eyebrow,
    harnesses,
    isDefaultAutoName,
    isCrossHarness,
    isMultiNode,
    isShared,
    isActive,
    isCooling,
    isEmpty,
    hasEnabled,
    enabledMemberCount,
    disabledMemberCount,
    isVisibleWhenEnabledOnly,
    isFeatured,
    badge,
  };
}

export function compareGroupSummaries(a: QuotaGroupSummary, b: QuotaGroupSummary): number {
  if (a.isFeatured !== b.isFeatured) return Number(b.isFeatured) - Number(a.isFeatured);
  if (a.isCooling !== b.isCooling) return Number(b.isCooling) - Number(a.isCooling);
  if (b.group.active !== a.group.active) return b.group.active - a.group.active;
  if (a.isCrossHarness !== b.isCrossHarness) return Number(b.isCrossHarness) - Number(a.isCrossHarness);
  if (b.group.members.length !== a.group.members.length) return b.group.members.length - a.group.members.length;
  const byTitle = a.title.localeCompare(b.title);
  return byTitle !== 0 ? byTitle : a.group.name.localeCompare(b.group.name);
}

const utf8 = new TextEncoder();

function truncateUtf8Bytes(text: string, maxBytes: number): string {
  let bytes = 0;
  let result = "";
  for (const ch of text) {
    const size = utf8.encode(ch).length;
    if (bytes + size > maxBytes) break;
    bytes += size;
    result += ch;
  }
  return result;
}

export function splitName(member: QuotaMember, groups: QuotaGroup[]): string {
  const names = new Set(groups.map(group => group.name));
  const raw = `${member.model} · ${member.nodeAlias}`;
  let name = truncateUtf8Bytes(raw, 256);
  for (let index = 2; names.has(name); index++) {
    const suffix = ` (${index})`;
    name = truncateUtf8Bytes(raw, 256 - utf8.encode(suffix).length) + suffix;
  }
  return name;
}

export function matchesGroup(group: QuotaGroup, needle: string, nodesById: Map<string, ExecutionNode>): boolean {
  if (!needle) return true;
  if (group.name.toLowerCase().includes(needle)) return true;
  return group.members.some(member => {
    const original = nodesById.get(member.nodeId)?.nodeName ?? "";
    return [member.harness, harnessName(member.harness), member.provider, member.model, member.nodeAlias, original]
      .some(field => field.toLowerCase().includes(needle));
  });
}
