import { HARNESS_ORDER } from "../api";
import type { ExecutionNode, QuotaGroup, QuotaMember } from "../types";

export type ArchiveInstance = {
  member: QuotaMember;
  group: QuotaGroup;
};

export type ModelArchive = {
  key: string;
  harness: string;
  provider: string;
  model: string;
  instances: ArchiveInstance[];
  groups: QuotaGroup[];
  enabledTotal: number;
  activeTotal: number;
  cooling: boolean;
  isShared: boolean;
  isMultiNode: boolean;
  isSplit: boolean;
  showProvider: boolean;
  relevant: boolean;
};

export type ArchiveSection = {
  harness: string;
  items: ModelArchive[];
};

export function quotaGroupElementId(groupId: string) {
  return `quota-group-${groupId}`;
}

export function archiveKey({ harness, provider, model }: Pick<QuotaMember, "harness" | "provider" | "model">) {
  return JSON.stringify([harness, provider, model]);
}

function harnessModelKey({ harness, model }: Pick<QuotaMember, "harness" | "model">) {
  return JSON.stringify([harness, model]);
}

export function defaultGroupName(member: Pick<QuotaMember, "harness" | "provider" | "model">) {
  return `${member.harness} / ${member.provider} / ${member.model}`;
}

export function isDefaultSingleGroup(group: QuotaGroup): boolean {
  return group.members.length === 1 && group.name === defaultGroupName(group.members[0]);
}

export function isGroupFeatured(group: QuotaGroup, cooling: Set<string>): boolean {
  return group.members.length !== 1 || group.active > 0 || cooling.has(group.groupId) || !isDefaultSingleGroup(group);
}

export function isGroupRelevant(group: QuotaGroup, cooling: Set<string>): boolean {
  return isGroupFeatured(group, cooling) || group.members.some(member => member.enabledEffortCount > 0);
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

export function primaryMergeGroup(archive: ModelArchive, localNodeId: string | undefined): QuotaGroup {
  return [...archive.groups].sort((a, b) => {
    if (b.members.length !== a.members.length) return b.members.length - a.members.length;
    const aLocal = Number(a.members.some(member => member.nodeId === localNodeId));
    const bLocal = Number(b.members.some(member => member.nodeId === localNodeId));
    if (bLocal !== aLocal) return bLocal - aLocal;
    return a.name.localeCompare(b.name);
  })[0];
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

export function buildArchives(
  groups: QuotaGroup[],
  cooling: Set<string>,
  localNodeId: string | undefined,
): ModelArchive[] {
  const providersMap = providersByHarnessModel(groups);
  const buckets = new Map<string, { harness: string; provider: string; model: string; instances: ArchiveInstance[] }>();
  for (const group of groups) {
    for (const member of group.members) {
      const key = archiveKey(member);
      const existing = buckets.get(key);
      if (existing) {
        existing.instances.push({ member, group });
      } else {
        buckets.set(key, {
          harness: member.harness,
          provider: member.provider,
          model: member.model,
          instances: [{ member, group }],
        });
      }
    }
  }

  const archives: ModelArchive[] = [];
  for (const [key, bucket] of buckets) {
    bucket.instances.sort((a, b) => {
      const aLocal = Number(a.member.nodeId === localNodeId);
      const bLocal = Number(b.member.nodeId === localNodeId);
      if (bLocal !== aLocal) return bLocal - aLocal;
      return a.member.nodeAlias.localeCompare(b.member.nodeAlias);
    });
    const seen = new Map<string, QuotaGroup>();
    for (const { group } of bucket.instances) {
      if (!seen.has(group.groupId)) seen.set(group.groupId, group);
    }
    const governing = Array.from(seen.values());
    const enabledTotal = bucket.instances.reduce((sum, item) => sum + item.member.enabledEffortCount, 0);
    const activeTotal = governing.reduce((sum, group) => sum + group.active, 0);
    const isCooling = governing.some(group => cooling.has(group.groupId));
    const isShared = governing.some(group => group.members.length > 1);
    const isMultiNode = bucket.instances.length > 1;
    const isSplit = governing.length > 1;
    const showProvider = (providersMap.get(harnessModelKey(bucket))?.size ?? 0) > 1;
    const relevant = enabledTotal > 0 || isMultiNode || isShared || isCooling || activeTotal > 0
      || governing.some(group => !isDefaultSingleGroup(group));
    archives.push({
      key,
      harness: bucket.harness,
      provider: bucket.provider,
      model: bucket.model,
      instances: bucket.instances,
      groups: governing,
      enabledTotal,
      activeTotal,
      cooling: isCooling,
      isShared,
      isMultiNode,
      isSplit,
      showProvider,
      relevant,
    });
  }

  archives.sort((a, b) => {
    if (a.isSplit !== b.isSplit) return Number(b.isSplit) - Number(a.isSplit);
    if (a.cooling !== b.cooling) return Number(b.cooling) - Number(a.cooling);
    if ((a.enabledTotal > 0) !== (b.enabledTotal > 0)) return Number(b.enabledTotal > 0) - Number(a.enabledTotal > 0);
    if (a.isMultiNode !== b.isMultiNode) return Number(b.isMultiNode) - Number(a.isMultiNode);
    const byModel = a.model.localeCompare(b.model);
    return byModel !== 0 ? byModel : a.provider.localeCompare(b.provider);
  });
  return archives;
}

export function groupArchivesByHarness(archives: ModelArchive[]): ArchiveSection[] {
  const byHarness = new Map<string, ModelArchive[]>();
  for (const item of archives) {
    const list = byHarness.get(item.harness);
    if (list) list.push(item);
    else byHarness.set(item.harness, [item]);
  }
  const order = new Map<string, number>(HARNESS_ORDER.map((name, index) => [name, index]));
  return Array.from(byHarness.entries())
    .sort(([a], [b]) => {
      const aRank = order.get(a) ?? Number.MAX_SAFE_INTEGER;
      const bRank = order.get(b) ?? Number.MAX_SAFE_INTEGER;
      return aRank !== bRank ? aRank - bRank : a.localeCompare(b);
    })
    .map(([harness, items]) => ({ harness, items }));
}

export function matchesArchive(archive: ModelArchive, needle: string, nodesById: Map<string, ExecutionNode>): boolean {
  if (!needle) return true;
  if ([archive.harness, archive.provider, archive.model].some(field => field.toLowerCase().includes(needle))) return true;
  return archive.instances.some(({ member, group }) => {
    const node = nodesById.get(member.nodeId);
    return member.nodeAlias.toLowerCase().includes(needle)
      || (node?.nodeName.toLowerCase().includes(needle) ?? false)
      || group.name.toLowerCase().includes(needle);
  });
}

export function matchesGroup(group: QuotaGroup, needle: string, nodesById: Map<string, ExecutionNode>): boolean {
  if (!needle) return true;
  if (group.name.toLowerCase().includes(needle)) return true;
  return group.members.some(member => {
    const node = nodesById.get(member.nodeId);
    return [member.harness, member.provider, member.model, member.nodeAlias, node?.nodeName ?? ""]
      .some(field => field.toLowerCase().includes(needle));
  });
}
