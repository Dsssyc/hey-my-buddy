import { HARNESS_ORDER } from "../api";
import { harnessName } from "../buddy-display";
import { modelServiceKey } from "../console-data";
import type { ConcurrencyGroup, CoolingGroup, ExecutionNode, GroupMember, StandaloneCooling } from "../types";

export type ConcurrencyBadge =
  | { kind: "crossHarness"; count: number }
  | { kind: "multiNode"; count: number }
  | { kind: "shared"; count: number }
  | { kind: "empty" };

export type ConcurrencyGroupSummary = {
  group: ConcurrencyGroup;
  title: string;
  eyebrow: { harness: string; provider: string } | null;
  harnesses: string[];
  isDefaultAutoName: boolean;
  isCrossHarness: boolean;
  isMultiNode: boolean;
  isShared: boolean;
  isActive: boolean;
  isEmpty: boolean;
  hasEnabled: boolean;
  enabledMemberCount: number;
  disabledMemberCount: number;
  isVisibleWhenEnabledOnly: boolean;
  isFeatured: boolean;
  badge: ConcurrencyBadge | null;
};

export type CoolingGroupSummary = {
  group: CoolingGroup;
  harnesses: string[];
  isCooling: boolean;
  distinctNodes: number;
  enabledMemberCount: number;
};

export type MemberGrouping = "flat" | "node" | "harness";

export type MemberBucket = {
  key: string;
  label: string;
  harness?: string;
  isRemoteNode?: boolean;
  members: GroupMember[];
};

export function concurrencyGroupElementId(groupId: string) {
  return `concurrency-group-${groupId}`;
}

export function coolingGroupElementId(groupId: string) {
  return `cooling-group-${groupId}`;
}

function harnessModelKey({ harness, model }: Pick<GroupMember, "harness" | "model">) {
  return JSON.stringify([harness, model]);
}

export function defaultGroupName(member: Pick<GroupMember, "harness" | "provider" | "model">) {
  return `${member.harness} / ${member.provider} / ${member.model}`;
}

export function providersByHarnessModel(groups: readonly { members: readonly GroupMember[] }[]): Map<string, Set<string>> {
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

export function compareHarnesses(a: string, b: string): number {
  const ra = harnessRank.get(a) ?? Number.MAX_SAFE_INTEGER;
  const rb = harnessRank.get(b) ?? Number.MAX_SAFE_INTEGER;
  return ra !== rb ? ra - rb : a.localeCompare(b);
}

export function uniqueHarnesses(members: readonly GroupMember[]): string[] {
  return [...new Set(members.map(member => member.harness))].sort(compareHarnesses);
}

export function visibleDefaultProviders(summaries: readonly ConcurrencyGroupSummary[]): Map<string, Set<string>> {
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

export function visibleSubtitle(summary: ConcurrencyGroupSummary, visibleProviders: Map<string, Set<string>>): string | null {
  if (!summary.eyebrow) return null;
  const key = harnessModelKey({ harness: summary.eyebrow.harness, model: summary.title });
  return (visibleProviders.get(key)?.size ?? 0) > 1 ? summary.eyebrow.provider : null;
}

export function describeConcurrencyGroup(group: ConcurrencyGroup): ConcurrencyGroupSummary {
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
  const isEmpty = members.length === 0;
  const isShared = members.length > 1;
  const isCrossHarness = harnesses.length > 1;
  const isMultiNode = distinctNodes > 1;

  const title = isDefaultAutoName ? first.model : group.name;
  const eyebrow = isDefaultAutoName ? { harness: first.harness, provider: first.provider } : null;

  let badge: ConcurrencyBadge | null = null;
  if (isEmpty) badge = { kind: "empty" };
  else if (isCrossHarness) badge = { kind: "crossHarness", count: members.length };
  else if (isMultiNode && distinctModels === 1) badge = { kind: "multiNode", count: distinctNodes };
  else if (isShared) badge = { kind: "shared", count: members.length };

  const isVisibleWhenEnabledOnly = hasEnabled || isActive || isEmpty;
  const isFeatured = isShared || group.limit !== null || !isDefaultAutoName || isActive || isEmpty;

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
    isEmpty,
    hasEnabled,
    enabledMemberCount,
    disabledMemberCount,
    isVisibleWhenEnabledOnly,
    isFeatured,
    badge,
  };
}

export function compareConcurrencySummaries(a: ConcurrencyGroupSummary, b: ConcurrencyGroupSummary): number {
  if (a.isFeatured !== b.isFeatured) return Number(b.isFeatured) - Number(a.isFeatured);
  if (b.group.active !== a.group.active) return b.group.active - a.group.active;
  if (a.isCrossHarness !== b.isCrossHarness) return Number(b.isCrossHarness) - Number(a.isCrossHarness);
  if (b.group.members.length !== a.group.members.length) return b.group.members.length - a.group.members.length;
  const byTitle = a.title.localeCompare(b.title);
  return byTitle !== 0 ? byTitle : a.group.name.localeCompare(b.group.name);
}

export function describeCoolingGroup(group: CoolingGroup, activeCoolingIds: ReadonlySet<string>): CoolingGroupSummary {
  return {
    group,
    harnesses: uniqueHarnesses(group.members),
    isCooling: activeCoolingIds.has(group.groupId),
    distinctNodes: new Set(group.members.map(member => member.nodeId)).size,
    enabledMemberCount: group.members.filter(member => member.enabledEffortCount > 0).length,
  };
}

export function compareCoolingSummaries(a: CoolingGroupSummary, b: CoolingGroupSummary): number {
  if (a.isCooling !== b.isCooling) return Number(b.isCooling) - Number(a.isCooling);
  if (b.group.members.length !== a.group.members.length) return b.group.members.length - a.group.members.length;
  return a.group.name.localeCompare(b.group.name);
}

export function sortMembers(members: readonly GroupMember[], localNodeId: string | undefined): GroupMember[] {
  return [...members].sort((a, b) => {
    const aEnabled = Number(a.enabledEffortCount > 0);
    const bEnabled = Number(b.enabledEffortCount > 0);
    if (bEnabled !== aEnabled) return bEnabled - aEnabled;
    const aLocal = Number(a.nodeId === localNodeId);
    const bLocal = Number(b.nodeId === localNodeId);
    if (bLocal !== aLocal) return bLocal - aLocal;
    const byHarness = compareHarnesses(a.harness, b.harness);
    if (byHarness !== 0) return byHarness;
    const byModel = a.model.localeCompare(b.model);
    if (byModel !== 0) return byModel;
    return a.nodeAlias.localeCompare(b.nodeAlias);
  });
}

export function bucketMembers(
  members: readonly GroupMember[],
  mode: MemberGrouping,
  localNodeId: string | undefined,
): MemberBucket[] {
  if (mode === "flat") return [{ key: "__all__", label: "", members: [...members] }];
  const buckets = new Map<string, MemberBucket>();
  for (const member of members) {
    if (mode === "node") {
      const existing = buckets.get(member.nodeId);
      if (existing) existing.members.push(member);
      else buckets.set(member.nodeId, {
        key: member.nodeId,
        label: member.nodeAlias,
        isRemoteNode: localNodeId !== undefined && member.nodeId !== localNodeId,
        members: [member],
      });
    } else {
      const key = `${member.harness}\0${member.provider}`;
      const existing = buckets.get(key);
      if (existing) existing.members.push(member);
      else buckets.set(key, {
        key,
        label: `${harnessName(member.harness)} · ${member.provider}`,
        harness: member.harness,
        members: [member],
      });
    }
  }
  const values = [...buckets.values()];
  if (mode === "node") {
    values.sort((a, b) => {
      const aLocal = Number(!a.isRemoteNode);
      const bLocal = Number(!b.isRemoteNode);
      if (bLocal !== aLocal) return bLocal - aLocal;
      return a.label.localeCompare(b.label);
    });
  } else {
    values.sort((a, b) => {
      const byHarness = compareHarnesses(a.harness ?? "", b.harness ?? "");
      return byHarness !== 0 ? byHarness : a.label.localeCompare(b.label);
    });
  }
  return values;
}

export function allModelServices(groups: readonly ConcurrencyGroup[]): GroupMember[] {
  const seen = new Map<string, GroupMember>();
  for (const group of groups) {
    for (const member of group.members) {
      seen.set(modelServiceKey(member), member);
    }
  }
  return [...seen.values()];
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

export function uniqueGroupName(raw: string, existingNames: ReadonlySet<string>): string {
  let name = truncateUtf8Bytes(raw, 256);
  for (let index = 2; existingNames.has(name); index++) {
    const suffix = ` (${index})`;
    name = truncateUtf8Bytes(raw, 256 - utf8.encode(suffix).length) + suffix;
  }
  return name;
}

export function splitName(member: GroupMember, groups: readonly { name: string }[]): string {
  const names = new Set(groups.map(group => group.name));
  return uniqueGroupName(`${member.model} · ${member.nodeAlias}`, names);
}

export function suggestedCoolingName(member: Pick<GroupMember, "harness" | "provider" | "model">, groups: readonly { name: string }[]): string {
  const names = new Set(groups.map(group => group.name));
  return uniqueGroupName(`${harnessName(member.harness)} · ${member.provider}`, names);
}

export function matchesGroup(
  group: { name: string; members: readonly GroupMember[] },
  needle: string,
  nodesById: ReadonlyMap<string, ExecutionNode>,
): boolean {
  if (!needle) return true;
  if (group.name.toLowerCase().includes(needle)) return true;
  return group.members.some(member => {
    const original = nodesById.get(member.nodeId)?.nodeName ?? "";
    return [member.harness, harnessName(member.harness), member.provider, member.model, member.nodeAlias, original]
      .some(field => field.toLowerCase().includes(needle));
  });
}

export function activeStandaloneServices(standalone: readonly StandaloneCooling[], now = Date.now()): StandaloneCooling[] {
  return standalone.filter(item => item.coolingUntil !== null && Date.parse(item.coolingUntil) > now);
}

export function memberPayload({ nodeId, harness, provider, model }: Pick<GroupMember, "nodeId" | "harness" | "provider" | "model">) {
  return { nodeId, harness, provider, model };
}
