import { z } from "zod";
import { nonblankString } from "../types";
import { pairingDirection } from "./types";

const utf8Bytes = (value: string) => new TextEncoder().encode(value).length;
const identifier = z.string().regex(/^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/);
const secret = z.string().regex(/^[0-9a-f]{64}$/);
const seed = z.string().regex(/^iroh:\/\/[0-9a-f]{32,128}$/);
const boundedText = (limit: number) => nonblankString.refine(value => utf8Bytes(value) <= limit);
const bridgeUrl = boundedText(2048).refine(value => {
  try {
    const parsed = new URL(value);
    return parsed.protocol === "https:" && Boolean(parsed.hostname)
      && !parsed.username && !parsed.password && !parsed.search && !parsed.hash;
  } catch {
    return false;
  }
});
const pairingLink = z.strictObject({
  v: z.literal(1), nodeId: identifier, boardId: identifier, nodeName: boundedText(128),
  pairRoute: nonblankString, seedUrl: seed, inviteId: identifier, inviteSecret: secret, direction: pairingDirection,
  mesh: z.strictObject({
    v: z.literal(1), bridge: bridgeUrl, bridgeToken: boundedText(1024), clusterSecret: secret,
    seeds: z.array(seed).min(1).max(9).refine(items => new Set(items).size === items.length),
  }).optional(),
});

function canonical(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(canonical);
  if (value !== null && typeof value === "object") {
    return Object.fromEntries(
      Object.keys(value as Record<string, unknown>).sort()
        .map(key => [key, canonical((value as Record<string, unknown>)[key])]),
    );
  }
  return value;
}

/** A local preview of the link's claims. The service validates the link when joining. */
export function parsePairingLinkPreview(raw: string) {
  const link = raw.trim();
  const payload = /^hmb-pair:\/\/([\w-]+)$/.exec(link)?.[1];
  if (!payload || link.length > 5500) return null;
  try {
    const bytes = atob(payload.replaceAll("-", "+").replaceAll("_", "/"));
    if (bytes.length > 4096) return null;
    if (btoa(bytes).replaceAll("+", "-").replaceAll("/", "_").replace(/=+$/, "") !== payload) return null;
    const json = new TextDecoder("utf-8", { fatal: true }).decode(Uint8Array.from(bytes, char => char.charCodeAt(0)));
    const rawValue: unknown = JSON.parse(json);
    if (JSON.stringify(canonical(rawValue)) !== json) return null;
    const parsed = pairingLink.safeParse(rawValue);
    if (!parsed.success) return null;
    const { nodeName, direction, mesh, nodeId, pairRoute } = parsed.data;
    if (pairRoute !== `hmb-pair-${nodeId}`) return null;
    return { nodeName, direction, hasMesh: mesh !== undefined };
  } catch {
    return null;
  }
}
